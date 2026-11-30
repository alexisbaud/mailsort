"""Moteur de la v2 : seuils proportionnels des types (étape 2), types copiés (étape 1), décisions
copiées, paires autorisées, « vu, aucun label » (plan J3, 3.4.1 à 3.4.3)."""

import random

import engine_j2
import pytest
from test_engine import CONFIG, primary, yes_no

from mailsort.engine import (
    NONE_OPTION,
    Adjustments,
    JevAnswers,
    decide,
    first_type,
    secondary_request,
    type_ranking,
)

TYPES = [t.id for t in CONFIG.types]
YES_NO = [lb.id for lb in CONFIG.yes_no_labels]


def answers(prim, secondary=None, **yn) -> JevAnswers:
    return JevAnswers(primary=prim, yes_no=yes_no(**yn), secondary=secondary)


def random_answers(rng: random.Random) -> JevAnswers:
    """Profil de types au hasard (souvent concentré sur 1 à 3 options), labels oui/non au
    hasard, second passage au hasard quand il serait demandé."""
    options = TYPES + [NONE_OPTION]
    weights = [rng.random() ** rng.choice([1, 3, 6]) for _ in options]
    for i in rng.sample(range(len(options)), rng.randint(1, 3)):
        weights[i] += rng.random() * 3
    total = sum(weights)
    prim = {o: round(w / total, 3) for o, w in zip(options, weights, strict=True)}
    yes_no = {i: round(rng.random(), 2) for i in YES_NO}
    secondary = None
    request = engine_j2.secondary_request(CONFIG, prim)
    if request is not None:
        raw = [rng.random() for _ in request.options]
        if rng.random() < 0.5:
            raw[request.options.index(request.candidate)] += rng.choice([2, 8, 20])
        sec_total = sum(raw)
        secondary = {o: v / sec_total for o, v in zip(request.options, raw, strict=True)}
    return JevAnswers(primary=prim, yes_no=yes_no, secondary=secondary)


def test_default_thresholds_give_exactly_the_j2_decisions():
    """Non-régression (3.4.1) : avec T = 0,60 partout et sans rien d'appris, les labels, les
    types, les règles et les doutes sont ceux de J2, sur 20 000 mails tirés au hasard."""
    rng = random.Random(20261130)
    seen_pair = seen_secondary = 0
    for _ in range(20_000):
        jev = random_answers(rng)
        locks = {}
        if rng.random() < 0.2:
            locks = {rng.choice(TYPES + YES_NO): rng.random() < 0.5}
        old = engine_j2.decide(CONFIG, jev, locks=locks)
        new = decide(CONFIG, jev, locks=locks)
        old_request = engine_j2.secondary_request(CONFIG, jev.primary)
        new_request = secondary_request(CONFIG, jev.primary)
        assert (old_request and vars(old_request)) == (new_request and vars(new_request)), jev
        if new.labels != old.labels and any(locks.values()):
            # Seul écart voulu : un label posé à la main écarte 🤔 To Review (correction 11).
            assert old.labels - new.labels == {"to_review"}, (jev, locks)
            continue
        assert new.labels == old.labels, (jev, locks)
        assert (new.primary_type, new.secondary_type) == (old.primary_type, old.secondary_type)
        assert dict(new.rules) == dict(old.rules)
        assert [vars(d) for d in new.doubts] == [vars(d) for d in old.doubts]
        seen_pair += "pair" in new.rules.values()
        seen_secondary += "secondary" in new.rules.values()
    assert seen_pair > 50 and seen_secondary > 50  # les deux règles ont bien été exercées


# ------------------------------------------------------------- étape 2 : seuils


def test_ranking_divides_by_each_threshold():
    probs = primary(payments=0.40, marketing=0.35, newsletters=0.25)
    assert type_ranking(CONFIG, probs)[:2] == ["payments", "marketing"]
    lowered = Adjustments(thresholds={"marketing": 0.40})
    assert type_ranking(CONFIG, probs, lowered)[:2] == ["marketing", "payments"]


def test_learned_threshold_posts_a_type_directly():
    """L'exemple de l'opérateur : facture notée 0,43 et acceptée → seuil 0,41."""
    probs = primary(payments=0.43, subscriptions_services=0.30, marketing=0.27)
    assert first_type(CONFIG, probs) is None
    learned = Adjustments(thresholds={"payments": 0.41})
    assert first_type(CONFIG, probs, learned) == ("payments", "direct")
    decision = decide(CONFIG, answers(probs), adjustments=learned)
    assert "payments" in decision.labels
    assert decision.rules["payments"] == "direct"


def test_newsletters_example_pair_rule_with_learned_threshold():
    """Exemple de la spec : Newsletters appris à 0,695 ; un mail noté Newsletters 0,46 et
    Marketing 0,40 demande maintenant 0,86 ≥ ⅔ × (0,695 + 0,60) = 0,863 : rien n'est posé.
    Newsletters et Marketing forment une paire interdite : la paire porte sur le premier."""
    probs = primary(newsletters=0.46, marketing=0.40, support=0.14)
    assert first_type(CONFIG, probs) == ("newsletters", "pair")
    learned = Adjustments(thresholds={"newsletters": 0.695})
    # Classement : Marketing 0,40/0,60 = 0,667 devant Newsletters 0,46/0,695 = 0,662.
    assert type_ranking(CONFIG, probs, learned)[:2] == ["marketing", "newsletters"]
    assert first_type(CONFIG, probs, learned) is None


def test_two_types_posted_directly_with_low_thresholds():
    probs = primary(payments=0.45, official_documents=0.40, marketing=0.15)
    learned = Adjustments(thresholds={"payments": 0.40, "official_documents": 0.38})
    assert secondary_request(CONFIG, probs, learned) is None  # pas de second passage
    decision = decide(CONFIG, answers(probs), adjustments=learned)
    assert {"payments", "official_documents"} <= decision.labels
    assert decision.rules["official_documents"] == "direct"


def test_never_more_than_two_types():
    probs = primary(payments=0.34, official_documents=0.33, tickets_bookings=0.33)
    learned = Adjustments(
        thresholds={"payments": 0.30, "official_documents": 0.30, "tickets_bookings": 0.30}
    )
    decision = decide(CONFIG, answers(probs), adjustments=learned)
    assert len(decision.labels & set(TYPES)) == 2


def test_secondary_trigger_and_pose_follow_the_threshold():
    probs = primary(payments=0.70, official_documents=0.25, marketing=0.05)
    assert secondary_request(CONFIG, probs) is None  # 0,25 < ½ × 0,60
    lowered = Adjustments(thresholds={"official_documents": 0.45})
    request = secondary_request(CONFIG, probs, lowered)
    assert request is not None and request.candidate == "official_documents"
    second = {o: 0.0 for o in request.options}
    second["official_documents"] = 0.55
    second[NONE_OPTION] = 0.45
    # 0,55 ≥ 7/6 × 0,45 = 0,525 : posé ; avec 0,60 par défaut, il faudrait 0,70.
    decision = decide(CONFIG, answers(probs, secondary=second), adjustments=lowered)
    assert decision.rules["official_documents"] == "secondary"
    assert "official_documents" not in decide(CONFIG, answers(probs, secondary=second)).labels


def test_learned_yes_no_threshold():
    jev = answers(primary(payments=0.9), banking=0.66)
    assert "banking" not in decide(CONFIG, jev).labels
    learned = Adjustments(thresholds={"banking": 0.64})
    assert "banking" in decide(CONFIG, jev, adjustments=learned).labels


# ------------------------------------------------------- étape 1 et décisions copiées


def test_copied_types_replace_step_two():
    jev = answers(primary(marketing=0.9))
    adjust = Adjustments(types=("payments",), types_source="ref1")
    decision = decide(CONFIG, jev, adjustments=adjust)
    assert decision.labels & set(TYPES) == {"payments"}
    assert decision.copied == {"payments": "ref1"}
    assert decision.rules["payments"] == "direct"  # un refus se lit « tel quel »


def test_copied_no_type_and_locks_still_win():
    jev = answers(primary(marketing=0.9))
    none = decide(CONFIG, jev, adjustments=Adjustments(types=(), types_source="ref1"))
    assert not none.labels & set(TYPES)
    assert not [d for d in none.doubts if d.family == "type"]
    locked = decide(
        CONFIG, jev, locks={"marketing": True}, adjustments=Adjustments(types=("payments",))
    )
    assert {"payments", "marketing"} <= locked.labels
    assert "marketing" not in locked.copied  # verrouillé : vient d'Alexis


def test_copied_yes_no_decision():
    jev = answers(primary(payments=0.9), banking=0.95)
    adjust = Adjustments(yes_no={"banking": False}, yes_no_sources={"banking": "ref2"})
    assert "banking" not in decide(CONFIG, jev, adjustments=adjust).labels
    jev = answers(primary(payments=0.9), banking=0.10)
    adjust = Adjustments(yes_no={"banking": True}, yes_no_sources={"banking": "ref2"})
    decision = decide(CONFIG, jev, adjustments=adjust)
    assert "banking" in decision.labels and decision.copied["banking"] == "ref2"


@pytest.mark.parametrize("allowed", [False, True])
def test_allowed_pair_lets_the_second_pass_post_both(allowed):
    probs = primary(payments=0.62, deliveries=0.33, marketing=0.05)
    adjust = Adjustments(
        allowed_pairs=frozenset({frozenset({"payments", "deliveries"})}) if allowed else frozenset()
    )
    request = secondary_request(CONFIG, probs, adjust)
    assert (request is not None) is allowed
    if allowed:
        second = {o: 0.0 for o in request.options}
        second["deliveries"] = 0.8
        second[NONE_OPTION] = 0.2
        decision = decide(CONFIG, answers(probs, secondary=second), adjustments=adjust)
        assert {"payments", "deliveries"} <= decision.labels


def test_seen_mail_keeps_to_review_away():
    jev = answers(primary(**{NONE_OPTION: 1.0}))
    assert "to_review" in decide(CONFIG, jev).labels
    decision = decide(CONFIG, jev, adjustments=Adjustments(no_review="vu1"))
    assert "to_review" not in decision.labels
    assert decision.review_skipped_by == "vu1"
    # Posé à la main : gardé, quoi qu'il arrive.
    locked = decide(CONFIG, jev, locks={"to_review": True}, adjustments=Adjustments(no_review="v"))
    assert "to_review" in locked.labels


def test_label_added_by_hand_removes_to_review():
    jev = answers(primary(**{NONE_OPTION: 1.0}))
    decision = decide(CONFIG, jev, locks={"to_reply": True})
    assert decision.labels == {"to_reply"}
