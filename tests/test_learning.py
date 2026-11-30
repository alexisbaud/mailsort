"""Apprentissage (plan J3, phases 3.3 et 3.4) : seuils appris, séparation à la demande, mail
corrigé le plus proche, paires interdites posées à la main, place prise par les corrections."""

import pytest
from test_runner import LABELS_YAML

from mailsort.config import TYPE_QUESTION, Learning, load_config
from mailsort.db import Database
from mailsort.engine import NONE_OPTION
from mailsort.jev import stored_fingerprints
from mailsort.learning import (
    Knowledge,
    LearningData,
    domain_key,
    learned_threshold,
    profile_distance,
    threshold_changes,
)
from mailsort.senders import parse_from

CONFIG = load_config(LABELS_YAML)
FP = stored_fingerprints(CONFIG, "jev-test")
TYPES = [t.id for t in CONFIG.types]
YES_NO = [lb.id for lb in CONFIG.yes_no_labels]
L = Learning()


# ===================================================== tableau du seuil appris


def test_no_correction_keeps_the_default():
    assert learned_threshold(0.60, [], [], L) == (0.60, "ok")


def test_only_acceptances_lower_the_threshold():
    assert learned_threshold(0.60, [0.43], [], L) == (0.41, "ok")  # l'exemple de l'opérateur
    assert learned_threshold(0.60, [0.50, 0.43, 0.55], [], L) == (0.41, "ok")
    # Une acceptation au-dessus du seuil ne le monte jamais (sens unique).
    assert learned_threshold(0.60, [0.90], [], L) == (0.60, "ok")


def test_only_refusals_raise_the_threshold():
    assert learned_threshold(0.60, [], [0.70], L) == (0.72, "ok")
    assert learned_threshold(0.60, [], [0.20], L) == (0.60, "ok")  # ne baisse jamais


def test_both_without_crossing():
    # Le seuil par défaut les respecte déjà.
    assert learned_threshold(0.60, [0.80], [0.30], L) == (0.60, "ok")
    # Déplacé juste assez : vers le bas (acceptation à 0,50) ou vers le haut (refus à 0,70).
    assert learned_threshold(0.60, [0.50], [0.30], L) == (0.48, "ok")
    assert learned_threshold(0.60, [0.90], [0.70], L) == (0.72, "ok")
    # Écart trop serré : le milieu entre les deux notes.
    assert learned_threshold(0.60, [0.65], [0.63], L) == (0.64, "ok")


def test_crossing_marks_incoherent():
    assert learned_threshold(0.60, [0.40], [0.50], L) == (0.60, "incoherent")
    assert learned_threshold(0.60, [0.50], [0.50], L) == (0.60, "incoherent")  # croisement exact


def test_bounds_and_saturation():
    assert learned_threshold(0.60, [0.20], [], L) == (0.30, "saturated")
    assert learned_threshold(0.60, [], [0.97], L) == (0.95, "saturated")
    assert learned_threshold(0.60, [0.32], [], L) == (0.30, "ok")
    custom = Learning(margin=0.05, min=0.40, max=0.90)
    assert learned_threshold(0.60, [0.43], [], custom) == (0.40, "saturated")


def test_profile_distance():
    assert profile_distance({"a": 1.0}, {"a": 1.0}) == 0
    assert profile_distance({"a": 1.0}, {"b": 1.0}) == 1
    assert profile_distance({"a": 0.6, "b": 0.4}, {"a": 0.5, "b": 0.5}) == pytest.approx(0.1)


def test_domain_key():
    consumer = L.consumer_domains
    assert domain_key(parse_from("Factures <factures@mail.operateur.fr>"), consumer) == (
        "operateur.fr"
    )
    assert domain_key(parse_from("Ami <ami.42@gmail.com>"), consumer) == "ami.42@gmail.com"
    assert domain_key(None, consumer) == ""


# ======================================================== base de test


def profile(**probs):
    result = {t: 0.0 for t in TYPES}
    result.update(probs)
    result[NONE_OPTION] = round(max(0.0, 1 - sum(probs.values())), 6)
    return result


class Box:
    """Une base de test : des mails avec expéditeur et notes, et des corrections."""

    def __init__(self, db: Database):
        self.db = db
        self.n = 0

    def mail(self, sender, types, applied=(), locks=None, **yes_no):
        self.n += 1
        message_id = f"m{self.n}"
        with self.db.transaction():
            self.db.add_message(message_id, f"t{self.n}", 1_000 + self.n)
            self.db.set_sender(message_id, parse_from(sender))
            self.db.save_answer(message_id, TYPE_QUESTION, FP[TYPE_QUESTION], types)
            for label_id in YES_NO:
                self.db.save_answer(
                    message_id, label_id, FP[label_id], {"yes": yes_no.get(label_id, 0.0)}
                )
            self.db.save_decision(message_id, set(applied), rules_fingerprint="r")
            for label_id, present in (locks or {}).items():
                self.db.set_lock(message_id, label_id, present)
        return message_id

    def correct(self, message_id, label_id, action, *, rule=None, source="gmail", text="x"):
        answers = self.db.answers(message_id)
        label = CONFIG.by_id[label_id]
        if label.family == "type":
            probability = answers[TYPE_QUESTION].probabilities[label_id]
        elif label_id in answers:
            probability = answers[label_id].probabilities["yes"]
        else:
            probability = None  # 🤔 To Review : pas de note
        with self.db.transaction():
            self.db._conn.execute("UPDATE corrections SET corrected_at = corrected_at WHERE 0")
            correction_id = self.db.record_correction(
                message_id,
                label_id,
                action,
                probability=probability,
                question_fingerprint=FP.get(label_id, FP[TYPE_QUESTION]),
                source=source,
                rule=rule,
                types_fingerprint=FP[TYPE_QUESTION],
                clean_text=text,
            )
            # Dates distinctes et croissantes : la plus récente est la dernière enregistrée.
            self.db._conn.execute(
                "UPDATE corrections SET corrected_at = ? WHERE id = ?",
                (f"2026-11-{correction_id:02d}T10:00:00+00:00", correction_id),
            )
        return correction_id

    def knowledge(self, config=CONFIG, **kwargs) -> Knowledge:
        return Knowledge.build(LearningData.load(self.db), config, FP, **kwargs)


@pytest.fixture
def box(tmp_path):
    with Database.open(tmp_path / "mailsort.db") as db:
        yield Box(db)


def entries(knowledge, label_id):
    return {
        (e.level, e.sender): (e.threshold, e.status)
        for e in knowledge.entries
        if e.label_id == label_id
    }


# ======================================================== seuils et séparation


def test_operator_invoice_example(box):
    bill = box.mail(
        "Opérateur <factures@operateur.fr>",
        profile(payments=0.43, subscriptions_services=0.30),
        locks={"payments": True},
    )
    box.correct(bill, "payments", "added")
    knowledge = box.knowledge()
    assert entries(knowledge, "payments") == {("domain", "operateur.fr"): (0.41, "ok")}
    other = parse_from("Opérateur <notifications@mail.operateur.fr>")
    adjust = knowledge.adjustments("new", other, {TYPE_QUESTION: profile(payments=0.42)}, "x")
    assert adjust.thresholds == {"payments": 0.41}


def test_operator_separation_example(box):
    """Spec v2 : Payments accepté sur factures@, Support accepté sur support@ : tout reste au
    domaine. Payments refusé sur promo@ : séparé pour Payments seulement."""
    bill = box.mail("Op <factures@operateur.fr>", profile(payments=0.45), locks={"payments": True})
    box.correct(bill, "payments", "added")
    help_ = box.mail("Op <support@operateur.fr>", profile(support=0.50), locks={"support": True})
    box.correct(help_, "support", "added")
    knowledge = box.knowledge()
    assert entries(knowledge, "payments") == {("domain", "operateur.fr"): (0.43, "ok")}

    promo = box.mail(
        "Op <promo@operateur.fr>",
        profile(payments=0.62, marketing=0.30),
        applied={"payments"},
        locks={"payments": False},
    )
    box.correct(promo, "payments", "removed", rule="direct")
    knowledge = box.knowledge()
    assert entries(knowledge, "payments") == {
        ("address", "factures@operateur.fr"): (0.43, "ok"),
        ("address", "promo@operateur.fr"): (0.64, "ok"),
    }
    assert entries(knowledge, "support") == {("domain", "operateur.fr"): (0.48, "ok")}
    contact = parse_from("Op <contact@operateur.fr>")
    adjust = knowledge.adjustments("new", contact, {TYPE_QUESTION: profile(support=0.5)}, "x")
    assert "payments" not in adjust.thresholds  # jamais corrigé sur Payments : par défaut
    assert adjust.thresholds["support"] == 0.48  # profite du seuil du domaine


def test_separation_by_display_name_then_incoherent(box):
    shop_a = box.mail(
        "Boutique A via Plateforme <ventes@plateforme.com>",
        profile(payments=0.45),
        locks={"payments": True},
    )
    box.correct(shop_a, "payments", "added")
    shop_b = box.mail(
        "Boutique B via Plateforme <ventes@plateforme.com>",
        profile(payments=0.65),
        applied={"payments"},
        locks={"payments": False},
    )
    box.correct(shop_b, "payments", "removed", rule="direct")
    knowledge = box.knowledge()
    assert entries(knowledge, "payments") == {
        ("name", "ventes@plateforme.com|boutique a"): (0.43, "ok"),
        ("name", "ventes@plateforme.com|boutique b"): (0.67, "ok"),
    }
    # Même nom, notes qui se croisent : incohérent après les deux niveaux.
    again = box.mail(
        "Boutique A <ventes@plateforme.com>",
        profile(payments=0.70),
        applied={"payments"},
        locks={"payments": False},
    )
    box.correct(again, "payments", "removed", rule="direct")
    knowledge = box.knowledge()
    assert entries(knowledge, "payments")[("name", "ventes@plateforme.com|boutique a")] == (
        0.60,
        "incoherent",
    )


def test_consumer_addresses_are_separate_senders(box):
    friend = box.mail(
        "Ami <ami@gmail.com>", profile(), locks={"family_friends": True}, family_friends=0.40
    )
    box.correct(friend, "family_friends", "added")
    knowledge = box.knowledge()
    assert entries(knowledge, "family_friends") == {("domain", "ami@gmail.com"): (0.38, "ok")}
    stranger = parse_from("Inconnu <inconnu@gmail.com>")
    assert knowledge.adjustments("n", stranger, {TYPE_QUESTION: profile()}, "x").thresholds == {}


def test_type_refusal_note_is_converted_by_rule(box):
    """Exemple Newsletters : posé par la règle de la paire à 0,45, retiré → 0,45 ÷ ⅔ + 0,02."""
    mail = box.mail(
        "Shop <news@boutique.fr>",
        profile(newsletters=0.45, marketing=0.40),
        applied={"newsletters"},
        locks={"newsletters": False},
    )
    box.correct(mail, "newsletters", "removed", rule="pair")
    assert entries(box.knowledge(), "newsletters") == {("domain", "boutique.fr"): (0.695, "ok")}


def test_quarantined_cancelled_and_ignored_corrections_do_not_count(box):
    bill = box.mail("Op <factures@operateur.fr>", profile(payments=0.45), locks={"payments": True})
    correction = box.correct(bill, "payments", "added")
    with box.db.transaction():
        box.db.quarantine([correction])
    assert box.knowledge().entries == []
    with box.db.transaction():
        box.db.release_quarantine()
    assert box.knowledge().entries
    with box.db.transaction():
        box.db._conn.execute(
            "INSERT INTO ignored_senders (sender, level, ignored_at) VALUES (?, ?, ?)",
            ("operateur.fr", "domain", "now"),
        )
    assert box.knowledge().entries == []
    with box.db.transaction():
        box.db._conn.execute("DELETE FROM ignored_senders")
        box.db.cancel_correction(correction)
    assert box.knowledge().entries == []


def test_current_note_is_used(box):
    """Le calcul utilise la note actuelle de Jev (après une nouvelle notation)."""
    bill = box.mail("Op <factures@operateur.fr>", profile(payments=0.45), locks={"payments": True})
    box.correct(bill, "payments", "added")
    with box.db.transaction():
        box.db.save_answer(bill, TYPE_QUESTION, FP[TYPE_QUESTION], profile(payments=0.70))
    # La description a « absorbé » la correction : retour au seuil par défaut.
    assert box.knowledge().entries[0].threshold == 0.60


def test_stale_correction_without_text_stops_counting(box):
    bill = box.mail("Op <factures@operateur.fr>", profile(payments=0.45), locks={"payments": True})
    box.correct(bill, "payments", "added", text=None)
    assert box.knowledge().entries  # sa note est à jour : elle compte
    with box.db.transaction():
        box.db.save_answer(bill, TYPE_QUESTION, "ancienne-version", profile(payments=0.45))
    assert box.knowledge().entries == []


def test_threshold_changes():
    from mailsort.learning import ThresholdEntry

    old = [
        {
            "label_id": "payments",
            "level": "domain",
            "sender": "op.fr",
            "threshold": 0.6,
            "status": "incoherent",
        },
        {
            "label_id": "banking",
            "level": "domain",
            "sender": "b.fr",
            "threshold": 0.5,
            "status": "ok",
        },
    ]
    new = [
        ThresholdEntry("payments", "domain", "op.fr", 0.41, "ok", 2, "op.fr", 0.6),
        ThresholdEntry("work", "address", "a@w.fr", 0.5, "ok", 1, "w.fr", 0.7),
    ]
    changes = {(c.label_id, c.old, c.new) for c in threshold_changes(old, new)}
    assert changes == {("payments", 0.6, 0.41), ("banking", 0.5, None), ("work", None, 0.5)}


# ===================================================== mail corrigé le plus proche


def test_step_one_copies_the_types_of_the_nearest_corrected_mail(box):
    """Exemple de la spec : factures et offres d'un opérateur, profils éloignés."""
    bill = box.mail(
        "Op <info@operateur.fr>",
        profile(payments=0.43, subscriptions_services=0.30),
        locks={"payments": True},
    )
    box.correct(bill, "payments", "added")
    offer = box.mail(
        "Op <info@operateur.fr>",
        profile(marketing=0.50, payments=0.30),
        applied={"payments", "marketing"},
        locks={"payments": False},
    )
    box.correct(offer, "payments", "removed", rule="direct")
    knowledge = box.knowledge()
    sender = parse_from("Op <info@operateur.fr>")
    new_bill = {TYPE_QUESTION: profile(payments=0.41, subscriptions_services=0.32)}
    adjust = knowledge.adjustments("n", sender, new_bill, FP[TYPE_QUESTION])
    assert (adjust.types, adjust.types_source) == (("payments",), bill)
    new_offer = {TYPE_QUESTION: profile(marketing=0.52, payments=0.28)}
    adjust = knowledge.adjustments("n", sender, new_offer, FP[TYPE_QUESTION])
    assert (adjust.types, adjust.types_source) == (("marketing",), offer)
    far = {TYPE_QUESTION: profile(support=0.9)}
    assert knowledge.adjustments("n", sender, far, FP[TYPE_QUESTION]).types is None
    # Autre version du profil : pas de distance calculée.
    assert knowledge.adjustments("n", sender, new_bill, "autre").types is None


def test_step_one_takes_the_most_recent_and_respects_pairs(box):
    sender = "Shop <shop@boutique.fr>"
    first = box.mail(sender, profile(payments=0.5, deliveries=0.4), locks={"payments": True})
    box.correct(first, "payments", "added")
    second = box.mail(
        sender,
        profile(payments=0.5, deliveries=0.4),
        applied={"payments"},
        locks={"deliveries": True},
    )
    box.correct(second, "deliveries", "added")  # paire interdite posée à la main
    adjust = box.knowledge().adjustments(
        "n",
        parse_from(sender),
        {TYPE_QUESTION: profile(payments=0.52, deliveries=0.38)},
        FP[TYPE_QUESTION],
    )
    assert adjust.types_source == second
    assert adjust.types == ("payments",)  # paire non autorisée chez lui : le premier seulement


def test_step_one_with_three_types_keeps_the_two_best(box):
    sender = "Shop <shop@boutique.fr>"
    mail = box.mail(
        sender,
        profile(payments=0.5, official_documents=0.3, tickets_bookings=0.2),
        applied={"payments"},
        locks={"official_documents": True, "tickets_bookings": True},
    )
    box.correct(mail, "official_documents", "added")
    box.correct(mail, "tickets_bookings", "added")
    adjust = box.knowledge().adjustments(
        "n",
        parse_from(sender),
        {TYPE_QUESTION: profile(payments=0.5, official_documents=0.3, tickets_bookings=0.2)},
        FP[TYPE_QUESTION],
    )
    # Classement par note ÷ T : Official Documents (0,30 ÷ 0,30 appris) passe devant Payments.
    assert adjust.types == ("official_documents", "payments")


def test_ignored_sender_learns_nothing(box):
    mail = box.mail("Shop <shop@boutique.fr>", profile(payments=0.45), locks={"payments": True})
    box.correct(mail, "payments", "added")
    with box.db.transaction():
        box.db._conn.execute(
            "INSERT INTO ignored_senders (sender, level, ignored_at) VALUES ('shop@boutique.fr',"
            " 'address', 'now')"
        )
    knowledge = box.knowledge()
    adjust = knowledge.adjustments(
        "n",
        parse_from("Shop <shop@boutique.fr>"),
        {TYPE_QUESTION: profile(payments=0.45)},
        FP[TYPE_QUESTION],
    )
    assert adjust.types is None and adjust.thresholds == {}


def test_incoherent_yes_no_label_copies_the_nearest_decision(box):
    """Exemple de la spec : relevés et offres de news@banque.fr, Banking accepté et refusé."""
    sender = "Banque <news@banque.fr>"
    statement = box.mail(
        sender, profile(official_documents=0.7), locks={"banking": True}, banking=0.55
    )
    box.correct(statement, "banking", "added")
    offer = box.mail(
        sender, profile(marketing=0.8), applied={"banking"}, locks={"banking": False}, banking=0.75
    )
    box.correct(offer, "banking", "removed", rule="direct")
    knowledge = box.knowledge()
    assert entries(knowledge, "banking")[("name", "news@banque.fr|banque")][1] == "incoherent"
    who = parse_from(sender)
    new = knowledge.adjustments(
        "n", who, {TYPE_QUESTION: profile(official_documents=0.72)}, FP[TYPE_QUESTION]
    )
    assert new.yes_no == {"banking": True} and new.yes_no_sources == {"banking": statement}
    new = knowledge.adjustments(
        "n", who, {TYPE_QUESTION: profile(marketing=0.78)}, FP[TYPE_QUESTION]
    )
    assert new.yes_no == {"banking": False}
    # Mis de côté tour à tour, chaque mail ne se retrouve pas grâce à l'autre : compté.
    (entry,) = knowledge.incoherent_entries("banking")
    assert not knowledge.resolved_by_neighbors(entry)
    # Avec un second relevé et une seconde offre, chacun est retrouvé : plus compté.
    statement2 = box.mail(
        sender, profile(official_documents=0.71), locks={"banking": True}, banking=0.5
    )
    box.correct(statement2, "banking", "added")
    offer2 = box.mail(
        sender, profile(marketing=0.79), applied={"banking"}, locks={"banking": False}, banking=0.8
    )
    box.correct(offer2, "banking", "removed", rule="direct")
    knowledge = box.knowledge()
    (entry,) = knowledge.incoherent_entries("banking")
    assert knowledge.resolved_by_neighbors(entry)


def test_seen_mail_and_labelled_mail(box):
    sender = "Asso <bonjour@asso.org>"
    seen = box.mail(sender, profile(), applied={"to_review"}, locks={"to_review": False})
    box.correct(seen, "to_review", "removed", rule="direct")
    knowledge = box.knowledge()
    adjust = knowledge.adjustments(
        "n", parse_from(sender), {TYPE_QUESTION: profile()}, FP[TYPE_QUESTION]
    )
    assert adjust.no_review == seen
    assert knowledge.entries == []  # « vu » n'est un refus d'aucun label
    labelled = box.mail(sender, profile(), locks={"work": True})
    box.correct(labelled, "work", "added")
    adjust = box.knowledge().adjustments(
        "n", parse_from(sender), {TYPE_QUESTION: profile()}, FP[TYPE_QUESTION]
    )
    assert adjust.no_review is None  # le plus récent a reçu un label


# ============================================================ paires


def pair_mail(box, sender, **kwargs):
    mail = box.mail(
        sender,
        profile(payments=0.6, deliveries=0.35),
        applied={"payments"},
        locks={"deliveries": True},
        **kwargs,
    )
    box.correct(mail, "deliveries", "added")
    return mail


def test_pair_allowed_for_a_sender_after_two_mails(box):
    pair_mail(box, "Shop <a@shop1.fr>")
    assert box.knowledge().pair_exceptions == set()
    pair_mail(box, "Shop <b@shop1.fr>")
    knowledge = box.knowledge()
    assert knowledge.pair_exceptions == {("deliveries", "payments", "shop1.fr")}
    assert frozenset({"payments", "deliveries"}) in knowledge.allowed_pairs("shop1.fr")
    assert knowledge.allowed_pairs("autre.fr") == frozenset()
    # Défaite chez lui (un des deux types retiré) : l'exception tombe.
    undone = box.mail(
        "Shop <c@shop1.fr>",
        profile(payments=0.6, deliveries=0.35),
        applied={"payments", "deliveries"},
        locks={"deliveries": False},
    )
    box.correct(undone, "deliveries", "removed", rule="secondary")
    assert box.knowledge().pair_exceptions == set()


def test_pair_allowed_everywhere_from_five_senders(box):
    for i in range(5):
        pair_mail(box, f"Shop <a@shop{i}.fr>")
        pair_mail(box, f"Shop <b@shop{i}.fr>")
        knowledge = box.knowledge()
        assert (("deliveries", "payments", "*") in knowledge.pair_exceptions) == (i == 4)
    assert knowledge.pair_senders[("deliveries", "payments")] == 5


# ============================================================== place


def test_serves(box):
    sender = "Op <factures@operateur.fr>"
    low = box.mail(sender, profile(payments=0.40, support=0.2), locks={"payments": True})
    low_id = box.correct(low, "payments", "added")
    high = box.mail(sender, profile(payments=0.50, marketing=0.2), locks={"payments": True})
    high_id = box.correct(high, "payments", "added")
    knowledge = box.knowledge()
    assert knowledge.serves(low_id)  # note acceptée la plus basse : fixe le seuil
    # La plus haute ne fixe pas le seuil, mais c'est la plus récente de son groupe de profils.
    assert knowledge.serves(high_id)
    near = box.mail(sender, profile(payments=0.51, marketing=0.2), locks={"payments": True})
    box.correct(near, "payments", "added")
    assert not box.knowledge().serves(high_id)  # un mail proche plus récent la remplace
