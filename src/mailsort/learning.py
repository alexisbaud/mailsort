"""Apprentissage (spec v2) : ce que les corrections d'Alexis changent au tri.

Tout se déduit des corrections en vigueur et des notes de Jev déjà en base, sans appeler Jev :
le résultat ne dépend que d'elles (pas de dérive dans le temps), et il est recalculé à chaque
passage. Seuls les changements sont enregistrés et écrits dans le journal.

- **Seuils appris** (`learned_threshold`) : pour chaque couple expéditeur + label corrigé, un
  seuil placé directement à partir de toutes ses corrections (tableau de la spec), entre
  `learning.min` et `learning.max`. Une acceptation ne fait que baisser le seuil, un refus que
  le monter.
- **Expéditeur** : le domaine principal (l'adresse complète pour une messagerie grand public).
  Si les corrections d'un expéditeur se croisent sur un label, il est séparé pour ce label
  seulement : par adresse, puis par nom affiché. La séparation n'est jamais mémorisée.
- **Types** : la note d'un refus est d'abord convertie selon la règle qui avait posé le type
  (÷ ⅔ pour la règle de la paire, ÷ 7/6 pour le second passage).
- **Mail corrigé le plus proche** : même domaine, profil de types à une distance d'au plus
  `learning.neighbor_max_distance`, mail corrigé le plus récemment. Il donne les types d'un
  mail (étape 1), la décision d'un label oui/non pour un expéditeur incohérent, et le « vu,
  aucun label » de 🤔 To Review (v2.1, correction 11).
- **Paires interdites posées à la main** : autorisées pour un expéditeur à partir de 2 mails,
  partout à partir de 5 expéditeurs ; une paire défaite chez un expéditeur y retombe.

Ne comptent pas : les corrections annulées ou en quarantaine, celles d'un expéditeur ignoré
(`learned ignore`), celles dont on ne connaît pas l'expéditeur, et une correction sans texte
dont la note est d'une ancienne version (v2.1, correction 6).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from mailsort.config import (
    REVIEW_LABEL_ID,
    SECONDARY_TYPE_QUESTION,
    TYPE_QUESTION,
    Config,
    Label,
    Learning,
)
from mailsort.db import Database, LearningRow
from mailsort.engine import (
    NO_ADJUSTMENTS,
    Adjustments,
    forbidden_pair,
    ordered_types,
    pair_allowed,
    type_fractions,
)
from mailsort.senders import Sender, registrable_domain

LEVELS = ("domain", "address", "name")
PAIR_SENDER_MIN_MAILS = 2
"""Mails d'un même expéditeur qui portent la paire avant de l'autoriser chez lui."""
PAIR_EVERYWHERE_MIN_SENDERS = 5
"""Expéditeurs qui autorisent la paire avant de l'autoriser partout."""
EVERYWHERE = "*"


# ================================================================== expéditeur


def domain_key(sender: Sender | None, consumer_domains: Iterable[str]) -> str:
    """L'expéditeur au sens large : le domaine principal, ou l'adresse complète pour une
    messagerie grand public. Chaîne vide si on ne sait rien de l'expéditeur."""
    if sender is None:
        return ""
    host = sender.address.rpartition("@")[2]
    if sender.address and host in set(consumer_domains):
        return sender.address
    return sender.domain or sender.address


def name_key(sender: Sender) -> str:
    """Clé d'un expéditeur au niveau du nom affiché : « adresse|nom »."""
    return f"{sender.address}|{sender.name}"


def fingerprints_for(fingerprints: Mapping[str, str], sender: Sender | None) -> Mapping[str, str]:
    """Empreintes des questions pour les mails d'un expéditeur : elles tiennent compte de ses
    notes (spec v2) quand `fingerprints` est un `versions.QuestionFingerprints`."""
    for_sender = getattr(fingerprints, "for_sender", None)
    return for_sender(sender) if for_sender is not None else fingerprints


def profile_distance(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    """Moitié de la somme des écarts, option par option : 0 = identiques, 1 = rien en commun."""
    return sum(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in set(a) | set(b)) / 2


# ============================================================== seuil appris


def learned_threshold(
    default: float, accepted: list[float], refused: list[float], learning: Learning
) -> tuple[float, str]:
    """Seuil appris d'un couple expéditeur + label et son statut (`ok`, `incoherent`,
    `saturated`), d'après le tableau de la spec v2."""
    margin = learning.margin
    if not accepted and not refused:
        return default, "ok"
    if accepted and not refused:
        raw = min(default, min(accepted) - margin)
    elif refused and not accepted:
        raw = max(default, max(refused) + margin)
    else:
        lowest_accepted, highest_refused = min(accepted), max(refused)
        if lowest_accepted <= highest_refused:
            return default, "incoherent"
        low, high = highest_refused + margin, lowest_accepted - margin
        if low > high:
            raw = (highest_refused + lowest_accepted) / 2  # écart trop serré : le milieu
        elif default < low:
            raw = low
        elif default > high:
            raw = high
        else:
            raw = default
    raw = round(raw, 6)
    if raw == default:
        return default, "ok"
    bounded = min(max(raw, learning.min), learning.max)
    return bounded, ("saturated" if bounded != raw else "ok")


@dataclass(frozen=True)
class Point:
    """Une correction utilisable pour un seuil."""

    correction_id: int
    message_id: str
    label_id: str
    accepted: bool
    note: float
    """Note actuelle de Jev, convertie pour un refus de type."""
    sender: Sender
    domain: str
    corrected_at: str


@dataclass(frozen=True)
class ThresholdEntry:
    label_id: str
    level: str
    """`domain`, `address` ou `name` : niveau de séparation."""
    sender: str
    """Clé à ce niveau : domaine (ou adresse grand public), adresse, ou « adresse|nom »."""
    threshold: float
    status: str
    corrections: int
    domain: str
    """Expéditeur au sens large qui contient cette clé."""
    default: float

    def as_row(self) -> dict[str, object]:
        return {
            "label_id": self.label_id,
            "level": self.level,
            "sender": self.sender,
            "threshold": self.threshold,
            "status": self.status,
            "corrections": self.corrections,
        }


def _entry(
    label_id: str,
    level: str,
    key: str,
    points: list[Point],
    default: float,
    learning: Learning,
    domain: str,
) -> ThresholdEntry:
    threshold, status = learned_threshold(
        default,
        [p.note for p in points if p.accepted],
        [p.note for p in points if not p.accepted],
        learning,
    )
    return ThresholdEntry(label_id, level, key, threshold, status, len(points), domain, default)


def _group(points: Iterable[Point], key: Any) -> dict[str, list[Point]]:
    groups: dict[str, list[Point]] = defaultdict(list)
    for point in points:
        groups[key(point)].append(point)
    return dict(sorted(groups.items()))


def learn_label(
    label_id: str,
    default: float,
    points: list[Point],
    learning: Learning,
    consumer_domains: Iterable[str],
) -> list[ThresholdEntry]:
    """Seuils appris d'un label, avec la séparation à la demande (spec v2, « Ce qu'est un
    expéditeur ») : domaine, puis adresse, puis nom affiché, seulement si les corrections se
    croisent. Une contradiction qui reste au nom affiché marque l'expéditeur incohérent."""
    consumer = set(consumer_domains)
    entries: list[ThresholdEntry] = []
    for domain, group in _group(points, lambda p: p.domain).items():
        entry = _entry(label_id, "domain", domain, group, default, learning, domain)
        if entry.status != "incoherent":
            entries.append(entry)
            continue
        is_address = "@" in domain and domain.rpartition("@")[2] in consumer
        by_address = {domain: group} if is_address else _group(group, lambda p: p.sender.address)
        for address, address_points in by_address.items():
            if not is_address:
                entry = _entry(
                    label_id, "address", address, address_points, default, learning, domain
                )
                if entry.status != "incoherent":
                    entries.append(entry)
                    continue
            for key, name_points in _group(address_points, lambda p: name_key(p.sender)).items():
                entries.append(
                    _entry(label_id, "name", key, name_points, default, learning, domain)
                )
    return entries


# ================================================================ données


@dataclass(frozen=True)
class Reference:
    """Un mail corrigé, candidat « mail corrigé le plus proche »."""

    message_id: str
    domain: str
    sender: Sender
    profile: Mapping[str, float]
    fingerprint: str | None
    corrected_at: str
    value: Any
    """Types laissés par Alexis (tuple), décision sur un label (bool), ou « seen » /
    « labelled » pour 🤔 To Review."""


@dataclass
class LearningData:
    """Ce que l'apprentissage lit dans la base, une fois par calcul."""

    rows: list[LearningRow]
    answers: dict[str, dict[str, Any]]
    """Réponses actuelles de Jev des mails corrigés : la note actuelle en vient."""
    final_labels: dict[str, set[str]]
    """Labels présents sur chaque mail corrigé : posés par le programme ou verrouillés présents,
    moins les verrouillés absents."""
    ignored: dict[str, str]
    pair_resets: dict[tuple[str, str], str] = field(default_factory=dict)
    """Paire interdite modifiée dans `labels.yaml` → date : les exceptions apprises pour elle
    repartent de zéro (seules les corrections plus récentes comptent)."""

    @classmethod
    def load(cls, db: Database) -> LearningData:
        rows = db.learning_rows()
        messages = {row.message_id for row in rows}
        applied = db.all_applied_labels()
        locks = db.all_locks()
        final = {}
        for message_id in messages:
            labels = set(applied.get(message_id, set()))
            for label_id, present in locks.get(message_id, {}).items():
                if present:
                    labels.add(label_id)
                else:
                    labels.discard(label_id)
            final[message_id] = labels
        return cls(
            rows=rows,
            answers=db.answers_for(messages),
            final_labels=final,
            ignored=db.ignored_senders(),
            pair_resets=db.pair_resets(),
        )


@dataclass(frozen=True)
class Note:
    """Note actuelle d'une correction : celle de Jev sur le mail s'il l'a encore, sinon celle
    gardée avec la correction."""

    probability: float | None
    fingerprint: str | None
    profile: Mapping[str, float] | None
    secondary: Mapping[str, float] | None
    types_fingerprint: str | None


def current_note(row: LearningRow, label: Label, answers: Mapping[str, Any]) -> Note:
    types = answers.get(TYPE_QUESTION)
    secondary = answers.get(SECONDARY_TYPE_QUESTION)
    stored = row.types_profile or {}
    profile = types.probabilities if types is not None else stored.get(TYPE_QUESTION)
    second = (
        secondary.probabilities if secondary is not None else stored.get(SECONDARY_TYPE_QUESTION)
    )
    types_fp = types.fingerprint if types is not None else row.types_fingerprint
    if label.family == "type":
        if types is not None:
            return Note(
                types.probabilities.get(label.id), types.fingerprint, profile, second, types_fp
            )
    else:
        answer = answers.get(label.id)
        if answer is not None:
            return Note(
                answer.probabilities.get("yes"), answer.fingerprint, profile, second, types_fp
            )
    return Note(row.current_probability, row.current_fingerprint, profile, second, types_fp)


# ================================================================== savoir


@dataclass
class Knowledge:
    """Tout ce qui est appris, prêt à servir pour chaque mail."""

    config: Config
    entries: list[ThresholdEntry] = field(default_factory=list)
    type_refs: dict[str, list[Reference]] = field(default_factory=dict)
    """Par expéditeur au sens large : mails corrigés sur au moins un type."""
    yes_no_refs: dict[tuple[str, str], list[Reference]] = field(default_factory=dict)
    """Par (label, expéditeur au sens large) : mails corrigés sur ce label."""
    review_refs: dict[str, list[Reference]] = field(default_factory=dict)
    """Par expéditeur au sens large : mails « vus » et mails où un label a été ajouté."""
    pair_exceptions: set[tuple[str, str, str]] = field(default_factory=set)
    """(type_a, type_b, expéditeur au sens large ou « * »)."""
    pair_senders: dict[tuple[str, str], int] = field(default_factory=dict)
    """Nombre d'expéditeurs qui autorisent chaque paire (journal, résumé)."""
    ignored: dict[str, str] = field(default_factory=dict)
    usable: list[Point] = field(default_factory=list)
    correction_messages: dict[int, str] = field(default_factory=dict)
    """Mail de chaque correction prise en compte."""
    _index: dict[tuple[str, str, str], ThresholdEntry] = field(default_factory=dict)

    # ------------------------------------------------------------ construction

    @classmethod
    def empty(cls, config: Config) -> Knowledge:
        return cls(config)

    @classmethod
    def build(
        cls,
        data: LearningData,
        config: Config,
        fingerprints: Mapping[str, str],
        *,
        exclude_messages: Iterable[str] = (),
    ) -> Knowledge:
        """Calcule tout à partir des corrections. `exclude_messages` : corrections de ces mails
        mises de côté (évaluation, « mis de côté tour à tour »)."""
        excluded = set(exclude_messages)
        learning = config.learning
        consumer = learning.consumer_domains
        knowledge = cls(config, ignored=dict(data.ignored))
        fractions = type_fractions(config)

        counted: list[tuple[LearningRow, Label, Note, str]] = []
        for row in data.rows:
            label = config.by_id.get(row.label_id)
            if row.message_id in excluded or label is None or not label.enabled:
                continue
            if row.quarantined or row.sender is None:
                continue
            domain = domain_key(row.sender, consumer)
            if not domain or knowledge.is_ignored(row.sender):
                continue
            note = current_note(row, label, data.answers.get(row.message_id, {}))
            counted.append((row, label, note, domain))
            knowledge.correction_messages[row.id] = row.message_id

        # Seuils appris --------------------------------------------------------
        points: dict[str, list[Point]] = defaultdict(list)
        for row, label, note, domain in counted:
            if label.family not in ("type", "domain", "action", "cleanup"):
                continue
            if note.probability is None:
                continue
            question = TYPE_QUESTION if label.family == "type" else label.id
            if not row.has_text and note.fingerprint != fingerprints_for(
                fingerprints, row.sender
            ).get(question):
                continue  # sans texte et renoté depuis : ne sert plus (v2.1, correction 6)
            value = note.probability
            if label.family == "type" and row.action == "removed":
                if row.rule == "pair":
                    value = value / fractions.pair
                elif row.rule == "secondary":
                    value = (note.secondary or {}).get(label.id, value) / fractions.second
            accepted = row.action == "added"
            points[label.id].append(
                Point(
                    row.id,
                    row.message_id,
                    label.id,
                    accepted,
                    value,
                    row.sender,
                    domain,
                    row.corrected_at,
                )
            )
        for label_id in sorted(points):
            label = config.by_id[label_id]
            knowledge.entries.extend(
                learn_label(
                    label_id,
                    config.default_threshold(label),
                    points[label_id],
                    learning,
                    consumer,
                )
            )
            knowledge.usable.extend(points[label_id])
        knowledge._index = {(e.label_id, e.level, e.sender): e for e in knowledge.entries}

        # Mails corrigés de référence -----------------------------------------
        type_ids = {t.id for t in config.types}
        type_latest: dict[str, tuple[str, LearningRow, Note, str]] = {}
        yes_no_latest: dict[tuple[str, str], tuple[LearningRow, Note, str]] = {}
        review_latest: dict[str, tuple[str, LearningRow, Note, str]] = {}
        for row, label, note, domain in counted:
            if row.label_id in type_ids:
                type_latest[row.message_id] = (row.corrected_at, row, note, domain)
            elif label.is_yes_no:
                yes_no_latest[(row.label_id, row.message_id)] = (row, note, domain)
            if row.label_id == REVIEW_LABEL_ID and row.action == "removed":
                review_latest[row.message_id] = ("seen", row, note, domain)
            elif row.action == "added" and row.label_id != REVIEW_LABEL_ID:
                review_latest[row.message_id] = ("labelled", row, note, domain)
        order = {t.id: i for i, t in enumerate(config.types)}
        for message_id, (_, row, note, domain) in type_latest.items():
            if note.profile is None:
                continue
            types = sorted(data.final_labels.get(message_id, set()) & type_ids, key=order.get)
            knowledge.type_refs.setdefault(domain, []).append(
                Reference(
                    message_id,
                    domain,
                    row.sender,
                    note.profile,
                    note.types_fingerprint,
                    row.corrected_at,
                    tuple(types),
                )
            )
        for (label_id, message_id), (row, note, domain) in yes_no_latest.items():
            if note.profile is None:
                continue
            knowledge.yes_no_refs.setdefault((label_id, domain), []).append(
                Reference(
                    message_id,
                    domain,
                    row.sender,
                    note.profile,
                    note.types_fingerprint,
                    row.corrected_at,
                    row.action == "added",
                )
            )
        for message_id, (value, row, note, domain) in review_latest.items():
            if note.profile is None:
                continue
            knowledge.review_refs.setdefault(domain, []).append(
                Reference(
                    message_id,
                    domain,
                    row.sender,
                    note.profile,
                    note.types_fingerprint,
                    row.corrected_at,
                    value,
                )
            )

        # Paires interdites posées à la main ----------------------------------
        knowledge._learn_pairs(counted, data.final_labels, data.pair_resets)
        return knowledge

    def _learn_pairs(
        self,
        counted: list[tuple[LearningRow, Label, Note, str]],
        final: Mapping[str, set[str]],
        resets: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        config = self.config
        types = [t.id for t in config.types]
        forbidden = sorted(
            {
                tuple(sorted((a, b)))
                for i, a in enumerate(types)
                for b in types[i + 1 :]
                if forbidden_pair(config, a, b)
            }
        )
        if not forbidden:
            return
        resets = resets or {}
        added: dict[str, dict[str, str]] = defaultdict(dict)
        removed: dict[str, dict[str, str]] = defaultdict(dict)
        domains: dict[str, str] = {}
        for row, _, _, domain in counted:
            domains[row.message_id] = domain
            target = added if row.action == "added" else removed
            target[row.message_id][row.label_id] = row.corrected_at
        posed: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        defeated: set[tuple[str, str, str]] = set()
        for message_id, domain in domains.items():
            present = final.get(message_id, set())
            for a, b in forbidden:
                since = resets.get((a, b), "")
                if {a, b} <= present and any(
                    at >= since for label_id, at in added[message_id].items() if label_id in (a, b)
                ):
                    posed[(a, b)][domain].add(message_id)
                for gone, kept in ((a, b), (b, a)):
                    if (
                        removed[message_id].get(gone, "") >= since
                        and gone in removed[message_id]
                        and kept in present
                    ):
                        defeated.add((a, b, domain))
        for (a, b), by_domain in posed.items():
            senders = [
                domain
                for domain, mails in by_domain.items()
                if len(mails) >= PAIR_SENDER_MIN_MAILS and (a, b, domain) not in defeated
            ]
            self.pair_senders[(a, b)] = len(senders)
            self.pair_exceptions.update((a, b, domain) for domain in senders)
            if len(senders) >= PAIR_EVERYWHERE_MIN_SENDERS:
                self.pair_exceptions.add((a, b, EVERYWHERE))

    # ------------------------------------------------------------ lecture

    def is_ignored(self, sender: Sender) -> bool:
        if not self.ignored:
            return False
        domain = domain_key(sender, self.config.learning.consumer_domains)
        candidates = {
            "domain": {domain, sender.domain},
            "address": {sender.address},
            "name": {sender.name, name_key(sender)},
        }
        return any(
            key in candidates.get(level, set()) for key, level in self.ignored.items() if key
        )

    def threshold_entry(self, label_id: str, sender: Sender) -> ThresholdEntry | None:
        """Seuil appris qui s'applique à un mail de cet expéditeur pour ce label : au niveau le
        plus fin qui existe (nom affiché, adresse, domaine), sinon aucun."""
        domain = domain_key(sender, self.config.learning.consumer_domains)
        for level, key in (
            ("name", name_key(sender)),
            ("address", sender.address),
            ("domain", domain),
        ):
            entry = self._index.get((label_id, level, key))
            if entry is not None:
                return entry
        return None

    def allowed_pairs(self, domain: str) -> frozenset[frozenset[str]]:
        return frozenset(
            frozenset((a, b))
            for a, b, sender in self.pair_exceptions
            if sender in (domain, EVERYWHERE)
        )

    def nearest(
        self,
        references: Iterable[Reference],
        profile: Mapping[str, float] | None,
        fingerprint: str | None,
        exclude: str | None = None,
    ) -> Reference | None:
        """Mail corrigé proche le plus récemment corrigé : même version de profil, distance au
        plus `learning.neighbor_max_distance`."""
        if profile is None:
            return None
        limit = self.config.learning.neighbor_max_distance
        best: Reference | None = None
        for ref in references:
            if ref.message_id == exclude or ref.fingerprint != fingerprint:
                continue
            if profile_distance(ref.profile, profile) > limit + 1e-9:
                continue
            if best is None or (ref.corrected_at, ref.message_id) > (
                best.corrected_at,
                best.message_id,
            ):
                best = ref
        return best

    def adjustments(
        self,
        message_id: str,
        sender: Sender | None,
        probabilities: Mapping[str, Mapping[str, float]],
        types_fingerprint: str | None,
    ) -> Adjustments:
        """Ce qui est appris pour ce mail."""
        config = self.config
        domain = domain_key(sender, config.learning.consumer_domains)
        if sender is None or not domain or self.is_ignored(sender):
            return NO_ADJUSTMENTS
        thresholds: dict[str, float] = {}
        notes: list[str] = []
        incoherent: list[str] = []
        for label in [*config.types, *config.yes_no_labels]:
            entry = self.threshold_entry(label.id, sender)
            if entry is None:
                continue
            if entry.status == "incoherent":
                incoherent.append(label.id)
            elif entry.threshold != entry.default:
                thresholds[label.id] = entry.threshold
                notes.append(f"seuil {label.id} {entry.threshold:.2f} ({entry.sender})")
        allowed = self.allowed_pairs(domain)
        for pair in sorted(sorted(p) for p in allowed):
            notes.append(f"paire {'+'.join(pair)} autorisée")
        profile = probabilities.get(TYPE_QUESTION)
        base = Adjustments(thresholds=thresholds, allowed_pairs=allowed)

        types: tuple[str, ...] | None = None
        types_source: str | None = None
        ref = self.nearest(self.type_refs.get(domain, ()), profile, types_fingerprint, message_id)
        if ref is not None and profile is not None:
            chosen = ordered_types(config, ref.value, profile, base)[:2]
            if len(chosen) == 2 and not pair_allowed(config, base, chosen[0], chosen[1]):
                chosen = chosen[:1]
            types, types_source = tuple(chosen), ref.message_id
            notes.append(f"types copiés de {ref.message_id} : {', '.join(chosen) or 'aucun'}")

        yes_no: dict[str, bool] = {}
        sources: dict[str, str] = {}
        for label_id in incoherent:
            if config.by_id[label_id].family == "type":
                continue
            ref = self.nearest(
                self.yes_no_refs.get((label_id, domain), ()),
                profile,
                types_fingerprint,
                message_id,
            )
            if ref is not None:
                yes_no[label_id] = bool(ref.value)
                sources[label_id] = ref.message_id
                notes.append(
                    f"{label_id} {'posé' if ref.value else 'non posé'} comme {ref.message_id}"
                )

        no_review: str | None = None
        ref = self.nearest(self.review_refs.get(domain, ()), profile, types_fingerprint, message_id)
        if ref is not None and ref.value == "seen":
            no_review = ref.message_id

        return Adjustments(
            thresholds=thresholds,
            types=types,
            types_source=types_source,
            yes_no=yes_no,
            yes_no_sources=sources,
            allowed_pairs=allowed,
            no_review=no_review,
            notes=tuple(notes),
        )

    # ------------------------------------------------------------ dossiers

    def incoherent_entries(self, label_id: str | None = None) -> list[ThresholdEntry]:
        return [
            e
            for e in self.entries
            if e.status == "incoherent" and (label_id is None or e.label_id == label_id)
        ]

    def resolved_by_neighbors(self, entry: ThresholdEntry) -> bool:
        """« Mis de côté tour à tour » (spec v2) : chaque mail corrigé de cet expéditeur sur ce
        label est-il retrouvé grâce aux autres mails corrigés proches ? Si oui, l'expéditeur
        ne compte pas pour les dossiers Claude."""
        config = self.config
        is_type = config.by_id[entry.label_id].family == "type"
        refs = (
            self.type_refs.get(entry.domain, [])
            if is_type
            else self.yes_no_refs.get((entry.label_id, entry.domain), [])
        )
        mine = [ref for ref in refs if self._matches(entry, ref.sender)]
        if not mine:
            return False
        for ref in mine:
            found = self.nearest(refs, ref.profile, ref.fingerprint, exclude=ref.message_id)
            if found is None:
                return False
            if is_type:
                if (entry.label_id in found.value) != (entry.label_id in ref.value):
                    return False
            elif found.value != ref.value:
                return False
        return True

    def _matches(self, entry: ThresholdEntry, sender: Sender) -> bool:
        if entry.level == "domain":
            return domain_key(sender, self.config.learning.consumer_domains) == entry.sender
        if entry.level == "address":
            return sender.address == entry.sender
        return name_key(sender) == entry.sender

    # ------------------------------------------------------------ place

    def serves(self, correction_id: int) -> bool:
        """La correction sert encore (v2.1, correction 6) : elle fixe un seuil appris (le
        seuil changerait sans elle), ou c'est la plus récente d'un groupe de mails proches
        pour les types (celle que l'étape 1 copie)."""
        point = next((p for p in self.usable if p.correction_id == correction_id), None)
        if point is not None:
            config = self.config
            label = config.by_id[point.label_id]
            same = [p for p in self.usable if p.label_id == point.label_id]
            with_it = learn_label(
                point.label_id,
                config.default_threshold(label),
                same,
                config.learning,
                config.learning.consumer_domains,
            )
            without = learn_label(
                point.label_id,
                config.default_threshold(label),
                [p for p in same if p.correction_id != correction_id],
                config.learning,
                config.learning.consumer_domains,
            )
            if _lookup(with_it, point) != _lookup(without, point):
                return True
        message_id = self.correction_messages.get(correction_id)
        for refs in self.type_refs.values():
            for ref in refs:
                if ref.message_id != message_id:
                    continue
                newer = [
                    other
                    for other in refs
                    if other.message_id != ref.message_id
                    and (other.corrected_at, other.message_id) > (ref.corrected_at, ref.message_id)
                    and self.nearest([other], ref.profile, ref.fingerprint) is not None
                ]
                return not newer
        return False


def _lookup(entries: list[ThresholdEntry], point: Point) -> tuple[float, str] | None:
    """Seuil qui s'applique au mail de cette correction, parmi `entries`."""
    index = {(e.level, e.sender): e for e in entries}
    for level, key in (
        ("name", name_key(point.sender)),
        ("address", point.sender.address),
        ("domain", point.domain),
    ):
        entry = index.get((level, key))
        if entry is not None:
            return entry.threshold, entry.status
    return None


# ================================================================== changements


@dataclass(frozen=True)
class ThresholdChange:
    label_id: str
    level: str
    sender: str
    domain: str
    old: float | None
    """Ancien seuil ; None : seuil par défaut (aucun seuil appris avant)."""
    new: float | None
    """Nouveau seuil ; None : retour au seuil par défaut."""
    status: str
    corrections: int


def threshold_changes(
    old_rows: Iterable[Mapping[str, object]],
    entries: Iterable[ThresholdEntry],
    consumer_domains: Iterable[str] = (),
) -> list[ThresholdChange]:
    """Couples dont le seuil ou le statut change, par rapport aux seuils enregistrés."""
    old = {(r["label_id"], r["level"], r["sender"]): r for r in old_rows}
    new = {(e.label_id, e.level, e.sender): e for e in entries}
    changes = []
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key), new.get(key)
        if (
            before is not None
            and after is not None
            and before["threshold"] == after.threshold
            and before["status"] == after.status
        ):
            continue
        label_id, level, sender = key
        changes.append(
            ThresholdChange(
                label_id=str(label_id),
                level=str(level),
                sender=str(sender),
                domain=after.domain
                if after is not None
                else _domain_of(str(level), str(sender), consumer_domains),
                old=float(before["threshold"]) if before is not None else None,  # type: ignore[arg-type]
                new=after.threshold if after is not None else None,
                status=after.status if after is not None else "ok",
                corrections=after.corrections if after is not None else 0,
            )
        )
    return changes


def _domain_of(level: str, sender: str, consumer_domains: Iterable[str]) -> str:
    """Expéditeur au sens large d'une clé de seuil appris."""
    if level == "domain":
        return sender
    address = sender.split("|", 1)[0]
    host = address.rpartition("@")[2]
    return domain_key(Sender(address, "", registrable_domain(host)), consumer_domains)


LEVEL_NAMES = {"domain": "domaine", "address": "adresse", "name": "nom affiché"}


def describe_change(change: ThresholdChange) -> str:
    """« payments · operateur.fr (domaine) : par défaut → 0,41 (1 correction) », pour le
    journal."""

    def value(threshold: float | None) -> str:
        return "par défaut" if threshold is None else f"{threshold:.2f}".replace(".", ",")

    status = {"incoherent": " — incohérent", "saturated": " — seuil saturé"}.get(change.status, "")
    return (
        f"{change.label_id} · {change.sender} ({LEVEL_NAMES.get(change.level, change.level)}) : "
        f"{value(change.old)} → {value(change.new)} ({change.corrections} correction(s))"
        f"{status}"
    )
