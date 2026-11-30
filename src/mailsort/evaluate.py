"""Mesure de qualité (`mailsort eval`) : le classement de Jev face à des labels Gmail posés à la
main ou par des filtres.

Pour chaque paire « label Gmail de référence » → « label de labels.yaml » :

- les mails qui portent la référence sont classés (réponses de Jev reprises si elles existent,
  sinon demandées, sans rien modifier dans Gmail) ;
- la population comparée réunit ces mails et tous ceux déjà classés dans la base ;
- on compte les accords et les désaccords : référence sans le label (oubli de Jev), label sans
  la référence (ajout de Jev).

Rien n'est modifié dans Gmail ; la règle « déjà répondu » n'entre pas en jeu (elle ne concerne
que ✉️ To Reply).

Depuis la v2, `eval` mesure aussi l'accord avec les corrections d'Alexis, avec les seuils par
défaut puis avec ce qui est appris (`corrections_agreement`), et compte les mails non corrigés
que l'apprentissage changerait.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from mailsort.config import SECONDARY_TYPE_QUESTION, TYPE_QUESTION, Config
from mailsort.db import Database
from mailsort.engine import NO_ADJUSTMENTS, Adjustments, decide
from mailsort.gmail import DEFAULT_QUERY, Gmail
from mailsort.jev import JevClient, to_jev_answers
from mailsort.learning import Knowledge, LearningData, fingerprints_for
from mailsort.sorter import DryRun, DryRunReport

DEFAULT_PAIRS: tuple[tuple[str, str], ...] = ()
"""Aucune comparaison par défaut : les labels classés à la main avant mailsort (« 💳 Paiements »,
« 📦 Réceptions ») n'existent plus. `--compare` en donne une explicitement."""


@dataclass
class Comparison:
    gmail_name: str
    label_id: str
    found: bool
    reference: int = 0
    population: int = 0
    agree_yes: int = 0
    agree_no: int = 0
    missed: list[str] = field(default_factory=list)
    """Mails qui portent la référence, mais pas le label selon Jev."""
    extra: list[str] = field(default_factory=list)
    """Mails qui ont le label selon Jev, mais pas la référence."""

    @property
    def agreement(self) -> float:
        return (self.agree_yes + self.agree_no) / self.population if self.population else 0.0

    @property
    def recall(self) -> float:
        return self.agree_yes / self.reference if self.reference else 0.0

    @property
    def precision(self) -> float:
        predicted = self.agree_yes + len(self.extra)
        return self.agree_yes / predicted if predicted else 0.0


def parse_pair(text: str, config: Config) -> tuple[str, str]:
    """« Nom du label Gmail=id » → (nom, id). Lève ValueError si la forme ou l'id est invalide."""
    name, sep, label_id = text.rpartition("=")
    name, label_id = name.strip(), label_id.strip()
    if not sep or not name or not label_id:
        raise ValueError(f"« {text} » : attendu « Nom du label Gmail=id_du_label »")
    if label_id not in config.by_id:
        raise ValueError(f"« {text} » : label inconnu dans labels.yaml : {label_id}")
    return name, label_id


class Evaluation:
    def __init__(
        self,
        box: Gmail,
        client: JevClient,
        db: Database,
        config: Config,
        pairs: Iterable[tuple[str, str]],
        *,
        user_addresses: Iterable[str] = (),
    ):
        self.box = box
        self.db = db
        self.config = config
        self.pairs = list(pairs)
        self.dry = DryRun(box, client, db, config, user_addresses=user_addresses)
        labels = {label.name.casefold(): label for label in box.list_labels()}
        self.references: dict[str, list[tuple[str, str]]] = {}
        for name, _ in self.pairs:
            found = labels.get(name.casefold())
            if found is not None and name not in self.references:
                self.references[name] = list(
                    box.list_messages(DEFAULT_QUERY, None, label_ids=[found.id])
                )

    def messages_to_classify(self) -> list[tuple[str, str]]:
        seen: dict[str, str] = {}
        for messages in self.references.values():
            for message_id, thread_id in messages:
                seen.setdefault(message_id, thread_id)
        return list(seen.items())

    def classify(self, progress: Callable[[], None] | None = None) -> DryRunReport:
        return self.dry.run(self.messages_to_classify(), progress=progress)

    def compare(self) -> list[Comparison]:
        predicted = self._predictions()
        results = []
        for name, label_id in self.pairs:
            if name not in self.references:
                results.append(Comparison(name, label_id, found=False))
                continue
            reference = {m for m, _ in self.references[name] if m in predicted}
            comparison = Comparison(
                name, label_id, found=True, reference=len(reference), population=len(predicted)
            )
            for message_id, labels in predicted.items():
                has = label_id in labels
                if message_id in reference:
                    if has:
                        comparison.agree_yes += 1
                    else:
                        comparison.missed.append(message_id)
                elif has:
                    comparison.extra.append(message_id)
                else:
                    comparison.agree_no += 1
            results.append(comparison)
        return results

    def _predictions(self) -> dict[str, frozenset[str]]:
        """Labels décidés pour chaque mail classé avec les questions actuelles."""
        fingerprints = self.dry.fingerprints
        predictions: dict[str, frozenset[str]] = {}
        senders = self.db.senders()
        for message_id in self.db.message_ids():
            answers = self.db.answers(message_id)
            expected = fingerprints_for(fingerprints, senders.get(message_id))
            if any(q not in answers or answers[q].fingerprint != fp for q, fp in expected.items()):
                continue
            probabilities = {q: answers[q].probabilities for q in fingerprints}
            if SECONDARY_TYPE_QUESTION in answers:
                probabilities[SECONDARY_TYPE_QUESTION] = answers[
                    SECONDARY_TYPE_QUESTION
                ].probabilities
            try:
                decision = decide(self.config, to_jev_answers(probabilities))
            except ValueError:
                continue  # second passage d'une ancienne liste de types : ignoré
            predictions[message_id] = decision.labels
        return predictions


# ====================================================== accord avec les corrections (v2)


@dataclass
class LabelAgreement:
    """Accord avec les corrections d'Alexis sur un label."""

    label_id: str
    corrections: int = 0
    default_ok: int = 0
    learned_ok: int = 0


@dataclass
class CorrectionsAgreement:
    """`mailsort eval` (spec v2) : les décisions du programme comparées aux corrections
    d'Alexis, avec les seuils par défaut puis avec ce qui est appris.

    Pour une mesure honnête, chaque mail corrigé est mis de côté à tour de rôle : ce qui est
    appris pour lui l'est seulement des autres corrections. Sinon, un seuil appris retrouverait
    toujours la correction dont il vient."""

    labels: dict[str, LabelAgreement] = field(default_factory=dict)
    mails: int = 0
    skipped: int = 0
    """Mails corrigés sans notes à jour (pas encore renotés) : non comptés."""
    uncorrected: int = 0
    """Mails non corrigés comparés."""
    uncorrected_changed: list[str] = field(default_factory=list)
    """Mails non corrigés dont les labels changent avec l'apprentissage."""
    changes: Counter[str] = field(default_factory=Counter)
    """Ces changements par label : « +payments », « -deletable »."""

    @property
    def corrections(self) -> int:
        return sum(a.corrections for a in self.labels.values())

    @property
    def default_ok(self) -> int:
        return sum(a.default_ok for a in self.labels.values())

    @property
    def learned_ok(self) -> int:
        return sum(a.learned_ok for a in self.labels.values())


def _current_probabilities(
    answers: dict[str, Any], fingerprints: Mapping[str, str]
) -> dict[str, dict[str, float]] | None:
    if any(q not in answers or answers[q].fingerprint != fp for q, fp in fingerprints.items()):
        return None
    probabilities = {q: answers[q].probabilities for q in fingerprints}
    if SECONDARY_TYPE_QUESTION in answers:
        probabilities[SECONDARY_TYPE_QUESTION] = answers[SECONDARY_TYPE_QUESTION].probabilities
    return probabilities


def _labels(
    config: Config,
    probabilities: Mapping[str, Mapping[str, float]],
    adjustments: Adjustments = NO_ADJUSTMENTS,
) -> frozenset[str] | None:
    try:
        return decide(config, to_jev_answers(probabilities), adjustments=adjustments).labels
    except ValueError:
        answers = dict(probabilities)
        answers.pop(SECONDARY_TYPE_QUESTION, None)  # second passage d'un autre premier type
        try:
            return decide(config, to_jev_answers(answers), adjustments=adjustments).labels
        except ValueError:
            return None


def corrections_agreement(
    db: Database, config: Config, fingerprints: Mapping[str, str]
) -> CorrectionsAgreement:
    """Accord avec les corrections, seuils par défaut puis seuils appris (sans Jev)."""
    data = LearningData.load(db)
    full = Knowledge.build(data, config, fingerprints)
    senders = db.senders()
    result = CorrectionsAgreement()
    evaluated = {t.id for t in config.types} | {lb.id for lb in config.yes_no_labels}

    wanted: dict[str, dict[str, bool]] = {}
    for row in data.rows:  # des plus anciennes aux plus récentes : la dernière l'emporte
        if row.quarantined or row.label_id not in evaluated:
            continue
        wanted.setdefault(row.message_id, {})[row.label_id] = row.action == "added"

    for message_id, labels in sorted(wanted.items()):
        probabilities = _current_probabilities(
            data.answers.get(message_id, {}),
            fingerprints_for(fingerprints, senders.get(message_id)),
        )
        if probabilities is None:
            result.skipped += 1
            continue
        alone = Knowledge.build(data, config, fingerprints, exclude_messages={message_id})
        adjustments = alone.adjustments(
            message_id,
            senders.get(message_id),
            probabilities,
            data.answers[message_id][TYPE_QUESTION].fingerprint,
        )
        default = _labels(config, probabilities)
        learned = _labels(config, probabilities, adjustments)
        if default is None or learned is None:
            result.skipped += 1
            continue
        result.mails += 1
        for label_id, present in labels.items():
            agreement = result.labels.setdefault(label_id, LabelAgreement(label_id))
            agreement.corrections += 1
            agreement.default_ok += (label_id in default) == present
            agreement.learned_ok += (label_id in learned) == present

    messages = db.messages()
    for message_id in db.message_ids("done"):
        record = messages[message_id]
        if message_id in wanted or record.from_user:
            continue
        expected = fingerprints_for(fingerprints, senders.get(message_id))
        probabilities = _current_probabilities(db.answers(message_id), expected)
        if probabilities is None:
            continue
        adjustments = full.adjustments(
            message_id,
            senders.get(message_id),
            probabilities,
            expected.get(TYPE_QUESTION),
        )
        result.uncorrected += 1
        if adjustments.empty:
            continue
        default = _labels(config, probabilities)
        learned = _labels(config, probabilities, adjustments)
        if default is None or learned is None or default == learned:
            continue
        result.uncorrected_changed.append(message_id)
        result.changes.update(f"+{i}" for i in learned - default)
        result.changes.update(f"-{i}" for i in default - learned)
    return result
