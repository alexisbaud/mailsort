"""Moteur de décision : des probabilités de Jev aux labels à poser.

Tout est pur : aucune entrée-sortie, aucun appel réseau. Les règles sont celles de la section
« Règles de décision » de la spec, appliquées dans cet ordre :

1. type principal : posé s'il atteint `primary_min`, ou si, avec un autre type en deuxième
   position, la somme des deux atteint `primary_pair_sum` ;
2. type secondaire (second passage) ;
3. paires interdites ;
4. labels oui/non ;
5. règle « déjà répondu » (✉️ To Reply) ;
6. verrous manuels (la correction d'Alexis l'emporte toujours) ;
7. protections (`protects_from`) ;
8. 🤔 To Review seulement pour un mail sans repère (ni type, ni domaine, ni nettoyage). Les
   doutes (score dans la zone de doute) ne posent pas le label et sont seulement notés.

Le programme appelle d'abord `secondary_request` pour savoir s'il faut un second passage des
types, puis `decide` avec toutes les réponses de Jev.

**Apprentissage (spec v2).** `Adjustments` porte ce que les corrections d'Alexis changent pour un
mail : un seuil par label (seuil appris de son expéditeur), les types copiés du mail corrigé le
plus proche (étape 1), une décision copiée pour un label oui/non d'un expéditeur incohérent, les
paires interdites autorisées, et un « vu, aucun label » qui écarte 🤔 To Review. Sans
ajustement, les règles sont exactement celles d'avant.

Les règles des types sont des fractions du seuil T de chaque type (étape 2, seuils
proportionnels) : pose directe à T, règle de la paire à `primary_pair_sum / (2 × primary_min)`
de T₁ + T₂ (⅔), second passage déclenché à `secondary_trigger / primary_min` de T (½) et posé
à `secondary_min / primary_min` de T (7/6). Avec T = `primary_min` partout, elles redonnent
exactement les seuils de `labels.yaml`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from mailsort.config import REPLY_LABEL_ID, REVIEW_LABEL_ID, Config

NONE_OPTION = "@none"
"""Option « None of the above » du choix de type (un `id` de label ne peut pas contenir `@`)."""

LANDMARK_FAMILIES = frozenset({"type", "domain", "cleanup"})
"""Familles qui donnent un repère au mail (règle 8)."""


class EngineError(ValueError):
    """Les réponses de Jev ne correspondent pas à la configuration (bug en amont)."""


@dataclass(frozen=True)
class SecondaryRequest:
    """Second passage des types à demander à Jev."""

    winner: str
    """Type principal, exclu des options."""
    candidate: str
    """Type qui a dépassé `secondary_trigger` au premier passage."""
    options: tuple[str, ...]
    """Options à proposer : les types sauf le gagnant, puis `NONE_OPTION`."""


@dataclass(frozen=True)
class JevAnswers:
    """Probabilités renvoyées par Jev pour un mail."""

    primary: Mapping[str, float]
    """Choix de type : une probabilité par type activé et pour `NONE_OPTION`."""
    yes_no: Mapping[str, float]
    """Une probabilité de « oui » par label oui/non activé (les clés en trop sont ignorées)."""
    secondary: Mapping[str, float] | None = None
    """Second passage des types, s'il a eu lieu."""


@dataclass(frozen=True)
class Doubt:
    """Une question dont la réponse est tombée dans la zone de doute."""

    family: str
    label_id: str
    """Label douteux ; pour le choix de type, l'option gagnante (éventuellement `NONE_OPTION`)."""
    probability: float


@dataclass(frozen=True)
class Adjustments:
    """Ce que l'apprentissage change pour un mail (spec v2). Vide : règles par défaut."""

    thresholds: Mapping[str, float] = field(default_factory=dict)
    """Seuil T d'un label pour ce mail (seuil appris) ; absent : seuil par défaut."""
    types: tuple[str, ...] | None = None
    """Étape 1 : types copiés du mail corrigé le plus proche (vide : « aucun type »). None :
    étape 2, seuils proportionnels."""
    types_source: str | None = None
    """Mail corrigé d'où viennent les types copiés."""
    yes_no: Mapping[str, bool] = field(default_factory=dict)
    """Décision copiée pour un label oui/non (expéditeur incohérent, mail corrigé proche)."""
    yes_no_sources: Mapping[str, str] = field(default_factory=dict)
    allowed_pairs: frozenset[frozenset[str]] = frozenset()
    """Paires interdites autorisées pour ce mail (exceptions apprises)."""
    no_review: str | None = None
    """Mail « vu, aucun label » proche : 🤔 To Review n'est pas posé (v2.1, correction 11)."""
    notes: tuple[str, ...] = ()
    """Ce qui a été appris pour ce mail, en clair (journal, CSV)."""

    @property
    def empty(self) -> bool:
        return self == NO_ADJUSTMENTS


NO_ADJUSTMENTS = Adjustments()


@dataclass(frozen=True)
class Decision:
    labels: frozenset[str]
    """Labels qui doivent être présents sur le mail, parmi les labels activés et 🤔 To Review."""
    primary_type: str | None
    secondary_type: str | None
    doubts: tuple[Doubt, ...]
    """Doutes réels : ni tranchés par un verrou, ni rendus sans objet par une protection."""
    blocked: frozenset[str]
    """Labels qui auraient été posés sans une protection."""
    review_reasons: tuple[str, ...]
    """Doutes et absence de repère, en clair pour le journal, `explain` et le CSV. Seule
    l'absence de repère pose 🤔 To Review : un mail peut avoir des doutes sans y aller."""
    no_landmark: bool = False
    """Aucun type, domaine ni nettoyage n'est posé (et aucune correction ne l'a tranché)."""
    rules: Mapping[str, str] = field(default_factory=dict)
    """Règle qui pose chaque label calculé : `direct` (seuil atteint, ou décision copiée d'un
    mail corrigé proche), `pair` (type posé par la règle de la paire) ou `secondary` (second
    passage). Les labels verrouillés n'y sont pas : ils viennent d'Alexis."""
    copied: Mapping[str, str] = field(default_factory=dict)
    """Label → mail corrigé proche d'où vient la décision (étape 1, ou label oui/non)."""
    review_skipped_by: str | None = None
    """Mail « vu, aucun label » qui a écarté 🤔 To Review de ce mail."""
    learned: tuple[str, ...] = ()
    """Ce que l'apprentissage a changé pour ce mail, en clair."""


# --------------------------------------------------------------------- outils


def forbidden_pair(config: Config, a: str, b: str) -> bool:
    """Vrai si `a` et `b` ne peuvent pas être types ensemble (`never_with`, dans les deux sens)."""
    return b in config.by_id[a].never_with or a in config.by_id[b].never_with


def pair_allowed(config: Config, adjustments: Adjustments, a: str, b: str) -> bool:
    """`a` et `b` peuvent être types ensemble : paire non interdite, ou autorisée pour ce mail
    par une exception apprise (spec v2, « Paires interdites posées à la main »)."""
    return not forbidden_pair(config, a, b) or frozenset((a, b)) in adjustments.allowed_pairs


def _check_probability(where: str, value: float) -> None:
    if not 0 <= value <= 1:
        raise EngineError(f"{where} : probabilité hors de [0, 1] ({value})")


def _check_options(where: str, probs: Mapping[str, float], expected: tuple[str, ...]) -> None:
    missing = [o for o in expected if o not in probs]
    extra = [o for o in probs if o not in expected]
    if missing or extra:
        raise EngineError(
            f"{where} : options attendues {list(expected)}, manquantes {missing}, en trop {extra}"
        )
    for option, value in probs.items():
        _check_probability(f"{where}[{option}]", value)


def _winner(probs: Mapping[str, float], order: tuple[str, ...]) -> tuple[str, float]:
    """Option la plus probable ; en cas d'égalité, la première dans l'ordre du fichier."""
    best = max(order, key=lambda o: (probs[o], -order.index(o)))
    return best, probs[best]


def _type_options(config: Config) -> tuple[str, ...]:
    return tuple(t.id for t in config.types) + (NONE_OPTION,)


@dataclass(frozen=True)
class TypeFractions:
    """Règles des types en fractions du seuil T (spec v2, étape 2)."""

    pair: float
    """Règle de la paire : note₁ + note₂ ≥ pair × (T₁ + T₂) (⅔ par défaut)."""
    trigger: float
    """Second passage déclenché si la note du 2ᵉ ≥ trigger × T (½)."""
    second: float
    """Second passage : type posé si sa note ≥ second × T (7/6)."""


def type_fractions(config: Config) -> TypeFractions:
    settings = config.settings.types
    base = settings.primary_min
    return TypeFractions(
        pair=settings.primary_pair_sum / (2 * base),
        trigger=settings.secondary_trigger / base,
        second=settings.secondary_min / base,
    )


def type_threshold(config: Config, adjustments: Adjustments, type_id: str) -> float:
    """Seuil T d'un type pour ce mail : appris, sinon `primary_min`."""
    return adjustments.thresholds.get(type_id, config.settings.types.primary_min)


def yes_no_threshold(config: Config, adjustments: Adjustments, label_id: str) -> float:
    return adjustments.thresholds.get(label_id, config.threshold_for(config.by_id[label_id]))


def _scaled(value: float, t: float, default: float) -> float:
    """Valeur de `labels.yaml` mise à l'échelle du seuil T. Avec T par défaut, la valeur exacte
    du fichier, sans arrondi de calcul : les règles restent identiques à celles d'avant."""
    return value if t == default else value * t / default


def type_ranking(
    config: Config, primary: Mapping[str, float], adjustments: Adjustments = NO_ADJUSTMENTS
) -> list[str]:
    """Types classés par note ÷ T, du plus fort au plus faible (ordre du fichier en cas
    d'égalité). « None of the above » ne se classe pas."""
    order = [t.id for t in config.types]

    def key(type_id: str) -> tuple[float, int]:
        score = primary.get(type_id, 0.0) / type_threshold(config, adjustments, type_id)
        return -score, order.index(type_id)

    return sorted(order, key=key)


def first_type(
    config: Config, primary: Mapping[str, float], adjustments: Adjustments = NO_ADJUSTMENTS
) -> tuple[str, str] | None:
    """Premier type posé et sa règle (`direct` ou `pair`), ou None (règle 1)."""
    ranking = type_ranking(config, primary, adjustments)
    if not ranking:
        return None
    settings = config.settings.types
    first = ranking[0]
    t_first = type_threshold(config, adjustments, first)
    if primary[first] >= t_first:
        return first, "direct"
    if len(ranking) > 1:
        second = ranking[1]
        t_second = type_threshold(config, adjustments, second)
        needed = _scaled(settings.primary_pair_sum, t_first + t_second, 2 * settings.primary_min)
        if primary[first] + primary[second] >= needed:
            return first, "pair"
    return None


def primary_confident(
    config: Config, primary: Mapping[str, float], adjustments: Adjustments = NO_ADJUSTMENTS
) -> bool:
    """Le premier type est assez sûr pour être posé (règle 1).

    Il l'est s'il atteint son seuil, ou si, avec le type suivant du classement, la somme des
    deux atteint la règle de la paire : Jev partage alors sa certitude entre deux types (par
    exemple une quittance, à la fois paiement et document officiel).
    """
    return first_type(config, primary, adjustments) is not None


def _second_candidate(
    config: Config, primary: Mapping[str, float], adjustments: Adjustments, first: str
) -> str | None:
    """Type suivant du classement qui forme une paire autorisée avec le premier."""
    for type_id in type_ranking(config, primary, adjustments):
        if type_id != first and pair_allowed(config, adjustments, first, type_id):
            return type_id
    return None


# ------------------------------------------------------------ second passage


def secondary_request(
    config: Config, primary: Mapping[str, float], adjustments: Adjustments = NO_ADJUSTMENTS
) -> SecondaryRequest | None:
    """Indique s'il faut reposer la question des types sans le premier type (règles 2 et 3).

    Pas de second passage si aucun type n'est posé, si les types sont copiés d'un mail corrigé
    proche (étape 1), si le type suivant du classement (en paire autorisée avec le premier) est
    déjà posé directement, ou s'il n'atteint pas le déclenchement (½ × T).
    """
    options = _type_options(config)
    _check_options("primary", primary, options)
    if adjustments.types is not None:
        return None
    found = first_type(config, primary, adjustments)
    if found is None:
        return None
    winner = found[0]
    candidate = _second_candidate(config, primary, adjustments, winner)
    if candidate is None:
        return None
    t = type_threshold(config, adjustments, candidate)
    settings = config.settings.types
    if primary[candidate] >= t:
        return None  # posé directement, sans second passage
    if primary[candidate] < _scaled(settings.secondary_trigger, t, settings.primary_min):
        return None
    return SecondaryRequest(
        winner=winner,
        candidate=candidate,
        options=tuple(o for o in options if o != winner),
    )


# ---------------------------------------------------------------- décision


def decide(
    config: Config,
    answers: JevAnswers,
    *,
    user_replied_last: bool = False,
    locks: Mapping[str, bool] | None = None,
    adjustments: Adjustments = NO_ADJUSTMENTS,
) -> Decision:
    """Applique les règles de décision.

    `user_replied_last` : l'utilisateur a répondu dans le fil après ce mail (règle 6 et
    v2.1, correction 3) : ✉️ To Reply n'est pas posé.
    `locks` : corrections manuelles, `id` → True (verrouillé présent) ou False (verrouillé absent).
    `adjustments` : ce que l'apprentissage change pour ce mail (spec v2).
    """
    locks = dict(locks or {})
    settings = config.settings
    by_id = config.by_id

    # 1. Type principal ------------------------------------------------------
    options = _type_options(config)
    _check_options("primary", answers.primary, options)
    winner, winner_probability = _winner(answers.primary, options)

    computed: set[str] = set()
    rules: dict[str, str] = {}
    copied: dict[str, str] = {}
    doubts: list[Doubt] = []
    primary_type: str | None = None
    secondary_type: str | None = None
    type_ids = {t.id for t in config.types}
    if adjustments.types is not None:
        # Étape 1 : les types d'Alexis sur le mail corrigé le plus proche, jamais plus de 2.
        chosen = [t for t in adjustments.types if t in type_ids][:2]
        for type_id in chosen:
            computed.add(type_id)
            rules[type_id] = "direct"
            if adjustments.types_source is not None:
                copied[type_id] = adjustments.types_source
        primary_type = chosen[0] if chosen else None
        secondary_type = chosen[1] if len(chosen) > 1 else None
    else:
        found = first_type(config, answers.primary, adjustments)
        if found is None:
            if not (winner == NONE_OPTION and winner_probability >= settings.types.primary_min):
                doubts.append(Doubt("type", winner, winner_probability))
        else:
            primary_type, rule = found
            computed.add(primary_type)
            rules[primary_type] = rule

        # 2-3. Type secondaire -----------------------------------------------
        if primary_type is not None:
            candidate = _second_candidate(config, answers.primary, adjustments, primary_type)
            if candidate is not None and answers.primary[candidate] >= type_threshold(
                config, adjustments, candidate
            ):
                secondary_type = candidate
                computed.add(candidate)
                rules[candidate] = "direct"
            else:
                request = secondary_request(config, answers.primary, adjustments)
                if request is not None and answers.secondary is not None:
                    _check_options("secondary", answers.secondary, request.options)
                    second, second_probability = _winner(answers.secondary, request.options)
                    t = type_threshold(config, adjustments, request.candidate)
                    if (
                        second == request.candidate
                        and second_probability
                        >= _scaled(settings.types.secondary_min, t, settings.types.primary_min)
                        and pair_allowed(config, adjustments, request.winner, second)
                    ):
                        secondary_type = second
                        computed.add(second)
                        rules[second] = "secondary"

    # 4. Labels oui/non ------------------------------------------------------
    yes_no_doubts: list[Doubt] = []
    for label in config.yes_no_labels:
        if label.id not in answers.yes_no:
            raise EngineError(f"yes_no : probabilité manquante pour « {label.id} »")
        probability = answers.yes_no[label.id]
        _check_probability(f"yes_no[{label.id}]", probability)
        if label.id in adjustments.yes_no:
            # Expéditeur incohérent : décision d'Alexis sur le mail corrigé le plus proche.
            if adjustments.yes_no[label.id]:
                computed.add(label.id)
                rules[label.id] = "direct"
            source = adjustments.yes_no_sources.get(label.id)
            if source is not None:
                copied[label.id] = source
            continue
        if probability >= yes_no_threshold(config, adjustments, label.id):
            computed.add(label.id)
            rules[label.id] = "direct"
        elif probability >= settings.doubt_min:
            yes_no_doubts.append(Doubt(label.family, label.id, probability))

    # 5. Déjà répondu --------------------------------------------------------
    replied_out: set[str] = set()
    if user_replied_last and REPLY_LABEL_ID in by_id:
        replied_out.add(REPLY_LABEL_ID)
        computed.discard(REPLY_LABEL_ID)

    # 6. Verrous manuels -----------------------------------------------------
    evaluated = {t.id for t in config.types} | {lb.id for lb in config.yes_no_labels}
    locked_present = {i for i, present in locks.items() if present and i in evaluated}
    locked_absent = {i for i, present in locks.items() if not present and i in evaluated}
    final = (computed - locked_absent) | locked_present

    # 7. Protections ---------------------------------------------------------
    protected_out: set[str] = set()
    for label_id in final:
        protected_out.update(by_id[label_id].protects_from)
    blocked = (final & protected_out) - locked_present
    final -= blocked

    # 8. Doutes et 🤔 To Review ----------------------------------------------
    for doubt in yes_no_doubts:
        if doubt.label_id in locks or doubt.label_id in protected_out:
            continue
        if doubt.label_id in replied_out:
            continue
        doubts.append(doubt)

    locked_families = {by_id[i].family for i in locks if i in by_id}
    # Une correction manuelle sur un label d'une famille tranche les doutes de cette famille.
    doubts = [d for d in doubts if d.family not in locked_families]
    reasons: list[str] = []
    for doubt in doubts:
        if doubt.family == "type":
            reasons.append(f"type incertain ({doubt.label_id} à {doubt.probability:.2f})")
        else:
            reasons.append(f"doute sur {doubt.label_id} ({doubt.probability:.2f})")

    has_landmark = any(by_id[i].family in LANDMARK_FAMILIES for i in final)
    no_landmark = not has_landmark and not (locked_families & LANDMARK_FAMILIES)
    if no_landmark:
        reasons.append("aucun repère : ni type, ni domaine, ni nettoyage")

    review_skipped_by: str | None = None
    review = by_id.get(REVIEW_LABEL_ID)
    if review is not None and review.enabled:
        # Un label posé à la main sur le mail : « c'est ça » (v2.1, correction 11), le
        # programme retire lui-même 🤔 To Review.
        wants_review = no_landmark and not locked_present
        if wants_review and adjustments.no_review is not None:
            wants_review = False  # « vu, aucun label » sur un mail proche
            review_skipped_by = adjustments.no_review
        if REVIEW_LABEL_ID in locks:
            wants_review = locks[REVIEW_LABEL_ID]
            review_skipped_by = None
        if wants_review:
            final.add(REVIEW_LABEL_ID)
            if REVIEW_LABEL_ID not in locks:
                rules[REVIEW_LABEL_ID] = "direct"

    return Decision(
        labels=frozenset(final),
        primary_type=primary_type,
        secondary_type=secondary_type,
        doubts=tuple(doubts),
        blocked=frozenset(blocked),
        review_reasons=tuple(reasons),
        no_landmark=no_landmark,
        rules={i: r for i, r in rules.items() if i in final and i not in locked_present},
        copied={i: m for i, m in copied.items() if i in final - locked_present},
        review_skipped_by=review_skipped_by,
        learned=adjustments.notes,
    )


def ordered_types(
    config: Config,
    types: Sequence[str],
    primary: Mapping[str, float],
    adjustments: Adjustments = NO_ADJUSTMENTS,
) -> list[str]:
    """Types dans l'ordre du classement de l'étape 2 (types inconnus du classement exclus)."""
    ranking = type_ranking(config, primary, adjustments)
    return sorted((t for t in types if t in ranking), key=ranking.index)
