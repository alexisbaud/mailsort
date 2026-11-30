"""Passages de tri : le passage à blanc (`DryRun`) et le vrai passage (`Runner`).

Pour chaque mail, les deux reprennent les réponses de Jev déjà enregistrées si leur empreinte est
à jour, sinon lisent le mail et interrogent Jev, puis appliquent les règles de décision. Les
réponses de Jev sont toujours enregistrées dans la base : relancer un passage (par exemple après un
changement de seuil) ne rappelle pas Jev.

Le passage à blanc ne modifie rien dans Gmail et n'enregistre pas les décisions. Le vrai passage
compare deux photos (v2.1, correction 9) : seul l'état final compte.

1. Il synchronise les labels (création, renommage) et repose un label supprimé dans Gmail sur
   les mails qui le portaient (correction 2).
2. **Photo de Gmail** : des listes d'identifiants seulement (tous les mails du périmètre, les
   mails de chaque label géré, la corbeille, les fils où Alexis a écrit). Si une liste échoue,
   le passage s'arrête avant de rien conclure.
3. Les intentions restées d'un passage interrompu sont vérifiées dans Gmail et la base remise
   d'accord (correction 1) : jamais prises pour des corrections.
4. **Photo de la base** : les labels posés par le programme et les verrous. Chaque écart avec
   Gmail est un geste d'Alexis : label retiré (refus, verrouillé « absent »), label ajouté
   (acceptation, verrouillé « présent »), geste annulé (correction effacée, correction 5),
   ✉️ To Reply retiré après une réponse (« répondu », sans effet sur l'apprentissage,
   correction 3). Le texte nettoyé du mail est gardé avec chaque correction (correction 6).
5. Il classe chaque mail et applique les règles, puis écrit l'écart dans Gmail, en enregistrant
   d'abord son intention. Il ne touche ni aux labels verrouillés, ni aux labels qu'il n'a pas
   posés, ni aux mails envoyés depuis une des adresses d'Alexis (correction 4).
6. En fin de passage, il garde la photo de la corbeille (utilisée par l'apprentissage, v2).
"""

from __future__ import annotations

import csv
import json
import logging
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from mailsort.addresses import UserAddresses
from mailsort.budget import MonthSpend, month_key
from mailsort.config import (
    REPLY_LABEL_ID,
    REVIEW_LABEL_ID,
    SECONDARY_TYPE_QUESTION,
    TYPE_QUESTION,
    Config,
)
from mailsort.db import Database, MessageRecord
from mailsort.engine import NONE_OPTION, Decision, EngineError, decide, secondary_request
from mailsort.gmail import (
    Gmail,
    GmailAuthError,
    GmailError,
    GmailLabelInfo,
    GmailMessage,
    GmailNotFoundError,
    GmailQuotaError,
    ThreadInfo,
    is_excluded,
)
from mailsort.jev import (
    JevAuthError,
    JevClient,
    JevError,
    ask,
    ask_secondary,
    cost_usd,
    stored_fingerprints,
    to_jev_answers,
)
from mailsort.labelsync import LabelSyncError, SyncResult, sync_labels
from mailsort.prepare import summarize

log = logging.getLogger("mailsort")

TOKENS_PER_MAIL_ESTIMATE = 2000
"""Moyenne mesurée : environ 1 450 tokens pour un mail court, jusqu'à 6 200 pour le plus long."""

MAX_CONSECUTIVE_ERRORS = 5
"""Au-delà de ce nombre d'erreurs d'affilée, le service en cause est sans doute en panne : le
passage s'arrête au lieu d'échouer sur chaque mail restant. Le suivant reprendra."""

STOPPING_ERRORS = (GmailAuthError, GmailQuotaError, JevAuthError, LabelSyncError)
"""Erreurs qui arrêtent le passage : réessayer mail par mail ne servirait à rien."""


def reply_too_old(config: Config, internal_date: int | None, now: float) -> bool:
    """Mail reçu il y a plus de `reply_max_age_days` jours : ✉️ To Reply n'y est jamais posé
    (v2.1, correction 3). `now` en secondes, `internal_date` en millisecondes."""
    if internal_date is None:
        return False
    return (now * 1000 - internal_date) > config.settings.reply_max_age_days * 86_400_000


REPOST_STATE = "repost_pending"
"""Labels supprimés dans Gmail dont la remise sur leurs mails n'est pas terminée."""


def _now() -> float:
    """Heure actuelle (secondes) ; remplacée dans les tests."""
    return time.time()


@dataclass
class DryRunReport:
    total: int = 0
    """Mails classés (hors mails ignorés et erreurs)."""
    label_counts: Counter[str] = field(default_factory=Counter)
    no_label: int = 0
    review_only: int = 0
    """Mails dont le seul label serait 🤔 To Review."""
    skipped: int = 0
    """Mails ignorés : envoyés, brouillons, spams, corbeille."""
    own: int = 0
    """Mails envoyés depuis une des adresses d'Alexis : jamais triés."""
    errors: list[tuple[str, str]] = field(default_factory=list)
    jev_calls: int = 0
    input_tokens: int = 0
    cached: int = 0
    """Mails classés sans appeler Jev, grâce aux réponses déjà enregistrées."""
    stopped: str | None = None
    """Raison de l'arrêt anticipé du passage (trop d'erreurs d'affilée), sinon None."""


@dataclass(frozen=True)
class Row:
    """Une ligne du CSV."""

    message_id: str
    date: str
    sender: str
    subject: str
    decision: Decision
    probabilities: dict[str, dict[str, float]]
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()

    @property
    def in_review(self) -> bool:
        return REVIEW_LABEL_ID in self.decision.labels

    @property
    def short_date(self) -> str:
        try:
            return parsedate_to_datetime(self.date).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return self.date[:16]


@dataclass(frozen=True)
class Note:
    """Un doute ou l'absence de repère pour un mail, avec les scores utiles."""

    key: str
    """`type`, `doubt:<id du label>` ou `no_landmark` : sert à regrouper les mails."""
    detail: str
    """En clair, avec les scores et les seuils."""


NO_LANDMARK = "no_landmark"
TYPE_DOUBT = "type"


@dataclass
class Classified:
    """Réponses de Jev pour un mail, et ce qu'il a fallu pour les obtenir."""

    probabilities: dict[str, dict[str, float]]
    message: GmailMessage | None
    """Le mail lu dans Gmail, s'il a fallu le lire (sinon None : réponses reprises)."""
    calls: int = 0
    input_tokens: int = 0
    own: bool = False
    """Mail envoyé depuis une des adresses d'Alexis : ni envoyé à Jev, ni trié."""


class Classifier:
    """Partagé par les deux passages : réponses de Jev (reprises ou demandées), fils, règles."""

    def __init__(
        self,
        box: Gmail,
        client: JevClient,
        db: Database,
        config: Config,
        *,
        user_addresses: Iterable[str] = (),
    ):
        self.box = box
        self.client = client
        self.db = db
        self.config = config
        self.fingerprints = stored_fingerprints(config, client.model)
        self.user_addresses = [box.profile_email(), *user_addresses]
        self.addresses = UserAddresses(self.user_addresses)
        self._threads: dict[str, ThreadInfo] = {}
        self._sent_threads: set[str] | None = None
        self._own_threads: set[str] | None = None
        self._addresses_checked = False

    def list_messages(self, query: str | None, limit: int | None) -> list[tuple[str, str]]:
        return list(self.box.list_messages(query, limit))

    def uncached_count(self, messages: Iterable[tuple[str, str]], *, force: bool = False) -> int:
        """Mails pour lesquels au moins une question devra être posée à Jev."""
        if force:
            return sum(1 for _ in messages)
        return sum(1 for message_id, _ in messages if self._missing_questions(message_id))

    def _missing_questions(self, message_id: str) -> list[str]:
        answers = self.db.answers(message_id)
        return [
            question
            for question, fingerprint in self.fingerprints.items()
            if question not in answers or answers[question].fingerprint != fingerprint
        ]

    def _user_wrote_in(self, thread_id: str) -> bool:
        """L'utilisateur a envoyé au moins un message dans ce fil.

        Une seule liste de ses messages envoyés (quelques unités de quota) remplace la lecture
        de chaque fil (10 unités chacune) : seuls les fils où il a écrit doivent être lus pour
        savoir si son message est le dernier (règle 6).
        """
        if self._sent_threads is None:
            self._sent_threads = {thread for _, thread in self.box.list_messages("in:sent")}
        if self._own_threads is None:
            self._own_threads = self.db.user_threads()
        return thread_id in self._sent_threads or thread_id in self._own_threads

    def _thread(self, thread_id: str) -> ThreadInfo:
        if thread_id not in self._threads:
            if self._user_wrote_in(thread_id):
                self._threads[thread_id] = self.box.thread_info(thread_id, self.addresses.is_user)
            else:
                self._threads[thread_id] = ThreadInfo(user_replied=False, last_from_user=False)
        return self._threads[thread_id]

    def _replied_after(self, thread_id: str, internal_date: int | None) -> bool:
        """Alexis a écrit dans le fil après ce mail (v2.1, correction 3)."""
        return self._thread(thread_id).replied_after(internal_date)

    # ------------------------------------------------------------ adresses d'Alexis

    def _check_addresses(self) -> None:
        """Si la liste des adresses d'Alexis a changé, chaque mail est vérifié de nouveau."""
        if self._addresses_checked:
            return
        self._addresses_checked = True
        fingerprint = self.addresses.fingerprint()
        if self.db.get_state("user_addresses") != fingerprint:
            with self.db.transaction():
                self.db.reset_from_user()
                self.db.set_state("user_addresses", fingerprint)

    def _is_own(self, message_id: str, record: MessageRecord | None) -> bool:
        """Mail déjà connu envoyé depuis une des adresses d'Alexis. Vérifié une seule fois par
        mail (en-tête `From`, sans lire le contenu) ; un nouveau mail l'est à sa lecture."""
        self._check_addresses()
        if record is None:
            return False
        if record.from_user is not None:
            return record.from_user
        headers = self.box.get_headers(message_id, ["From"])
        own = self.addresses.is_user(headers.get("From"))
        with self.db.transaction():
            self.db.set_from_user(message_id, own)
        return own

    def _state(self, message: GmailMessage, thread: ThreadInfo) -> dict[str, Any]:
        return summarize(
            message.headers,
            message.plain,
            message.html,
            message.attachments,
            user_addresses=self.user_addresses,
            user_replied=thread.user_replied,
        ).to_state()

    def _spend(self, input_tokens: int, kind: str) -> None:
        """Compte un appel à Jev dans la dépense du mois (à appeler dans une transaction)."""
        self.db.add_spend(month_key(_now()), "jev", kind, cost_usd(input_tokens))

    def _classify(
        self, message_id: str, thread_id: str, *, force: bool = False, kind: str = "new"
    ) -> Classified | None:
        """Réponses de Jev pour un mail : reprises de la base si elles sont à jour, sinon
        demandées (puis enregistrées). Renvoie None pour un mail à ignorer (envoyé, brouillon,
        spam, corbeille)."""
        missing = list(self.fingerprints) if force else self._missing_questions(message_id)
        classified = Classified(probabilities={}, message=None)
        state: dict[str, Any] | None = None

        if missing:
            message = self.box.get_message(message_id)
            if is_excluded(message):
                return None
            classified.message = message
            if self.addresses.is_user(message.headers.get("From")):
                # Mail d'Alexis : enregistré pour ne plus jamais le relire, jamais trié.
                with self.db.transaction():
                    self.db.add_message(message_id, thread_id, message.internal_date)
                    self.db.set_from_user(message_id, True)
                classified.own = True
                return classified
            state = self._state(message, self._thread(thread_id))
            result = ask(self.client, self.config, state, missing)
            with self.db.transaction():
                self.db.add_message(message_id, thread_id, message.internal_date)
                self.db.set_from_user(message_id, False)
                for question, probabilities in result.probabilities.items():
                    self.db.save_answer(
                        message_id, question, self.fingerprints[question], probabilities
                    )
                self._spend(result.input_tokens, kind)
            classified.calls += 1
            classified.input_tokens += result.input_tokens

        answers = self.db.answers(message_id)
        probabilities = {q: answers[q].probabilities for q in self.fingerprints}

        request = secondary_request(self.config, probabilities[TYPE_QUESTION])
        if request is not None:
            cached = answers.get(SECONDARY_TYPE_QUESTION)
            if cached is None or set(cached.probabilities) != set(request.options):
                if classified.message is None:
                    classified.message = self.box.get_message(message_id)
                if state is None:
                    state = self._state(classified.message, self._thread(thread_id))
                second = ask_secondary(self.client, self.config, state, request)
                with self.db.transaction():
                    self.db.save_answer(
                        message_id,
                        SECONDARY_TYPE_QUESTION,
                        self.fingerprints[TYPE_QUESTION],
                        second.probabilities[SECONDARY_TYPE_QUESTION],
                    )
                    self._spend(second.input_tokens, kind)
                classified.calls += 1
                classified.input_tokens += second.input_tokens
                probabilities[SECONDARY_TYPE_QUESTION] = second.probabilities[
                    SECONDARY_TYPE_QUESTION
                ]
            else:
                probabilities[SECONDARY_TYPE_QUESTION] = cached.probabilities
        classified.probabilities = probabilities
        return classified

    def _decide(
        self,
        probabilities: Mapping[str, Mapping[str, float]],
        thread_id: str,
        locks: Mapping[str, bool] | None = None,
        internal_date: int | None = None,
    ) -> Decision:
        """Applique les règles. Le fil n'est lu (« déjà répondu ») que si ✉️ To Reply est en
        jeu (posé ou en doute, sans verrou) et qu'Alexis a écrit dans ce fil : To Reply n'est
        pas posé s'il a répondu après ce mail."""
        answers = to_jev_answers(probabilities)
        locks = dict(locks or {})
        decision = decide(self.config, answers, locks=locks)
        reply = self.config.by_id.get(REPLY_LABEL_ID)
        if (
            reply is not None
            and reply.enabled
            and REPLY_LABEL_ID not in locks
            and REPLY_LABEL_ID in probabilities
            and probabilities[REPLY_LABEL_ID]["yes"] >= self.config.settings.doubt_min
            and self._replied_after(thread_id, internal_date)
        ):
            decision = decide(self.config, answers, user_replied_last=True, locks=locks)
        return decision


class DryRun(Classifier):
    """Classe sans rien modifier dans Gmail ; les décisions ne sont pas enregistrées."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.report = DryRunReport()
        self.rows: list[Row] = []

    def process(self, message_id: str, thread_id: str) -> None:
        """Classe un mail. Les erreurs d'accès (clé, jeton, quota du jour) remontent et arrêtent
        le passage ; les autres sont comptées et le passage continue."""
        try:
            self._process(message_id, thread_id)
        except STOPPING_ERRORS:
            raise
        except GmailNotFoundError:
            self.report.skipped += 1
        except (GmailError, JevError, EngineError) as exc:
            self.report.errors.append((message_id, str(exc)))
            raise

    def _process(self, message_id: str, thread_id: str) -> None:
        record = self.db.get_message(message_id)
        if self._is_own(message_id, record):
            self.report.own += 1
            return
        kind = "background" if record is not None and record.status == "done" else "new"
        classified = self._classify(message_id, thread_id, kind=kind)
        if classified is None:
            self.report.skipped += 1
            return
        if classified.own:
            self.report.own += 1
            return
        if classified.calls:
            self._count_call(classified.input_tokens, classified.calls)
        probabilities = classified.probabilities
        internal_date = (
            classified.message.internal_date
            if classified.message is not None
            else (record.internal_date if record is not None else None)
        )
        decision = self._decide(probabilities, thread_id, internal_date=internal_date)
        self._tally(decision, called_jev=bool(classified.calls))
        headers = (
            classified.message.headers
            if classified.message is not None
            else self.box.get_headers(message_id, ["From", "Subject", "Date"])
        )
        self.rows.append(
            Row(
                message_id=message_id,
                date=str(headers.get("Date") or ""),
                sender=str(headers.get("From") or ""),
                subject=str(headers.get("Subject") or ""),
                decision=decision,
                probabilities=probabilities,
            )
        )

    def _count_call(self, tokens: int, calls: int = 1) -> None:
        self.report.jev_calls += calls
        self.report.input_tokens += tokens

    def _tally(self, decision: Decision, called_jev: bool) -> None:
        report = self.report
        report.total += 1
        report.label_counts.update(decision.labels)
        if not decision.labels:
            report.no_label += 1
        elif decision.labels == {REVIEW_LABEL_ID}:
            report.review_only += 1
        if not called_jev:
            report.cached += 1

    def run(
        self,
        messages: Iterable[tuple[str, str]],
        progress: Callable[[], None] | None = None,
    ) -> DryRunReport:
        consecutive = 0
        for message_id, thread_id in messages:
            try:
                self.process(message_id, thread_id)
                consecutive = 0
            except STOPPING_ERRORS:
                raise
            except (GmailError, JevError, EngineError):
                consecutive += 1
                if consecutive >= MAX_CONSECUTIVE_ERRORS:
                    self.report.stopped = (
                        f"{consecutive} erreurs d'affilée : passage arrêté, Gmail ou Jev semble "
                        "indisponible."
                    )
                    break
            if progress:
                progress()
        return self.report

    def write_csv(self, path: Path) -> None:
        write_rows_csv(self.config, self.rows, path)


def write_rows_csv(
    config: Config, rows: Iterable[Row], path: Path, *, changes: bool = False
) -> None:
    """Une ligne par mail : identifiants, en-têtes, labels, raisons, probabilités. Avec
    `changes`, deux colonnes de plus : labels ajoutés et retirés dans Gmail par ce passage."""
    type_options = [t.id for t in config.types] + [NONE_OPTION]
    yes_no = [label.id for label in config.yes_no_labels]
    order = {label.id: i for i, label in enumerate(config.labels)}

    def names(ids: Iterable[str]) -> str:
        return " ".join(config.by_id[i].name for i in sorted(ids, key=lambda i: order.get(i, 999)))

    columns = ["message_id", "date", "from", "subject", "labels"]
    if changes:
        columns += ["added", "removed"]
    columns += (
        ["review_reasons", "to_review"]
        + [f"type:{o}" for o in type_options]
        + ["secondary"]
        + yes_no
    )
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        for row in rows:
            primary = row.probabilities[TYPE_QUESTION]
            secondary = row.probabilities.get(SECONDARY_TYPE_QUESTION)
            values = [row.message_id, row.date, row.sender, row.subject, names(row.decision.labels)]
            if changes:
                values += [names(row.added), names(row.removed)]
            values += [
                " | ".join(row.decision.review_reasons),
                "yes" if row.in_review else "no",
                *(f"{primary.get(o, 0):.3f}" for o in type_options),
                " ".join(f"{k}={v:.2f}" for k, v in (secondary or {}).items()),
                *(f"{row.probabilities[q]['yes']:.3f}" for q in yes_no),
            ]
            writer.writerow(values)


# ================================================================ vrai passage


@dataclass
class RunReport:
    listed: int = 0
    """Mails dans le périmètre du passage."""
    total: int = 0
    """Mails classés (hors mails ignorés et erreurs)."""
    new: int = 0
    """Mails classés pour la première fois."""
    asked: int = 0
    """Mails pour lesquels Jev a été interrogé (nouveaux ou questions modifiées)."""
    skipped: int = 0
    own: int = 0
    """Mails envoyés depuis une des adresses d'Alexis : jamais triés (correction 4)."""
    changed: int = 0
    """Mails modifiés dans Gmail."""
    added: Counter[str] = field(default_factory=Counter)
    removed: Counter[str] = field(default_factory=Counter)
    label_counts: Counter[str] = field(default_factory=Counter)
    """Labels présents après le passage, sur les mails du périmètre."""
    no_label: int = 0
    review_only: int = 0
    doubts: Counter[str] = field(default_factory=Counter)
    """Nombre de mails par label en doute (`type` pour un type incertain)."""
    corrections: list[tuple[str, str, str]] = field(default_factory=list)
    """Corrections manuelles repérées : (mail, label, « added » ou « removed »)."""
    cancelled: list[tuple[str, str]] = field(default_factory=list)
    """Gestes annulés par Alexis (correction 5) : (mail, label)."""
    answered: int = 0
    """✉️ To Reply retirés parce qu'Alexis a répondu (par lui ou par le programme)."""
    reconciled: int = 0
    """Mails dont une intention d'un passage interrompu a été remise d'accord (correction 1)."""
    reposted: Counter[str] = field(default_factory=Counter)
    """Labels supprimés dans Gmail, reposés sur leurs mails (correction 2)."""
    trashed: int | None = None
    """Mails passés dans la corbeille depuis le passage précédent (None : première photo)."""
    deferred: Counter[str] = field(default_factory=Counter)
    """Mails laissés pour plus tard, par raison : `per_pass` (plafond du passage), `budget`
    (travail de fond, budget du mois atteint), `hard_cap` (nouveaux mails, plafond de
    sécurité), `jev_down` (Jev ne répond plus pendant ce passage)."""
    jev_mails: int = 0
    """Mails envoyés à Jev pendant ce passage."""
    jev_failures: int = 0
    """Mails que Jev n'a pas pu noter (erreur ou réponse mal formée)."""
    spend: MonthSpend | None = None
    """Dépense du mois à la fin du passage."""
    errors: list[tuple[str, str]] = field(default_factory=list)
    jev_calls: int = 0
    input_tokens: int = 0
    stopped: str | None = None
    sync: SyncResult | None = None

    def as_stats(self) -> dict[str, object]:
        """Compteurs enregistrés dans la table `runs` (aucun texte de mail)."""
        return {
            "listed": self.listed,
            "total": self.total,
            "new": self.new,
            "asked": self.asked,
            "skipped": self.skipped,
            "own": self.own,
            "changed": self.changed,
            "added": dict(self.added),
            "removed": dict(self.removed),
            "labels": dict(self.label_counts),
            "no_label": self.no_label,
            "review_only": self.review_only,
            "doubts": dict(self.doubts),
            "corrections": len(self.corrections),
            "cancelled": len(self.cancelled),
            "answered": self.answered,
            "reconciled": self.reconciled,
            "reposted": dict(self.reposted),
            "trashed": self.trashed,
            "deferred": dict(self.deferred),
            "jev_mails": self.jev_mails,
            "jev_failures": self.jev_failures,
            "errors": len(self.errors),
            "jev_calls": self.jev_calls,
            "input_tokens": self.input_tokens,
            "stopped": self.stopped,
        }


@dataclass
class _Change:
    message_id: str
    decision: Decision
    probabilities: dict[str, dict[str, float]]
    added: frozenset[str]
    removed: frozenset[str]
    message: GmailMessage | None


@dataclass
class _Gestures:
    """Écart entre la photo de Gmail et celle de la base, pour un mail."""

    locks: dict[str, bool]
    """Verrous après les gestes."""
    base: set[str]
    """Labels considérés comme posés par le programme après les gestes."""
    corrections: list[tuple[str, str]] = field(default_factory=list)
    cancelled: list[tuple[str, int]] = field(default_factory=list)
    """(label, identifiant de la correction annulée)."""
    answered: list[str] = field(default_factory=list)


class Runner(Classifier):
    """Vrai passage : pose et retire les labels dans Gmail."""

    def __init__(self, *args: Any, force: bool = False, keep_rows: bool = False, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.force = force
        """`resort --all` : repose toutes les questions, même celles déjà à jour."""
        self.keep_rows = keep_rows
        self.report = RunReport()
        self.gmail_ids: dict[str, str] = {}
        self.present: dict[str, set[str]] = {}
        self.trash: set[str] = set()
        self._changes: list[_Change] = []
        self._jev_down = False
        self._month = month_key(_now())
        self._spend_now = self.db.month_spend(self._month)

    # --------------------------------------------------------------- préparation

    @property
    def tracked(self) -> set[str]:
        """Labels que le programme gère sur les mails : les labels évalués et 🤔 To Review."""
        return {i for i in self._evaluated if i in self.gmail_ids}

    def prepare(self, query: str | None, limit: int | None) -> list[tuple[str, str]]:
        """Synchronise les labels, prend la photo de Gmail et remet d'accord les intentions
        d'un passage interrompu. Toutes les listes sont lues avant de rien conclure : si
        l'une échoue, l'erreur remonte et le passage s'arrête sans rien écrire."""
        sync = sync_labels(self.box, self.db, self.config)
        self.report.sync = sync
        self.gmail_ids = dict(sync.gmail_ids)
        missing = sorted(i for i in self._evaluated if i not in self.gmail_ids)
        if missing:
            raise LabelSyncError(f"Labels Gmail manquants après synchronisation : {missing}")
        self._check_addresses()
        self._repost(sync.recreated)

        # Photo de Gmail : des listes d'identifiants seulement.
        messages = self.list_messages(query, limit)
        in_scope = {message_id for message_id, _ in messages}
        present: dict[str, set[str]] = {}
        for label_id in sorted(self.tracked):
            for message_id, _ in self.box.list_messages(
                None, None, label_ids=[self.gmail_ids[label_id]]
            ):
                if message_id in in_scope:
                    present.setdefault(message_id, set()).add(label_id)
        trash = {
            message_id
            for message_id, _ in self.box.list_messages("in:trash", None, include_spam_trash=True)
        }
        self._sent_threads = {thread for _, thread in self.box.list_messages("in:sent")}
        self.present = present
        self.trash = trash
        previous = self.db.trash_photo()
        self.report.trashed = None if previous is None else len(trash - previous)
        self.report.listed = len(messages)

        self._reconcile(in_scope)
        return messages

    @property
    def _evaluated(self) -> set[str]:
        ids = {t.id for t in self.config.types} | {lb.id for lb in self.config.yes_no_labels}
        review = self.config.by_id.get(REVIEW_LABEL_ID)
        if review is not None and review.enabled:
            ids.add(REVIEW_LABEL_ID)
        return ids

    def _repost(self, recreated: Iterable[str]) -> None:
        """Label supprimé dans Gmail puis recréé : reposé sur les mails qui le portaient
        (posé par le programme ou verrouillé « présent »), avant la photo de Gmail. Sa
        disparition n'est donc jamais vue comme des refus. Si le passage s'arrête en route,
        le suivant reprend (état `repost_pending`)."""
        pending = set(json.loads(self.db.get_state(REPOST_STATE) or "[]")) | set(recreated)
        pending = {label_id for label_id in pending if label_id in self.gmail_ids}
        if not pending:
            return
        with self.db.transaction():
            self.db.set_state(REPOST_STATE, json.dumps(sorted(pending)))
        applied = self.db.all_applied_labels()
        locks = self.db.all_locks()
        for label_id in sorted(pending):
            targets = {m for m, labels in applied.items() if label_id in labels}
            targets |= {m for m, values in locks.items() if values.get(label_id) is True}
            for message_id in sorted(targets):
                with self.db.transaction():
                    self.db.add_intents(message_id, add=[label_id])
                try:
                    self.box.modify_labels(message_id, [self.gmail_ids[label_id]], [])
                except GmailNotFoundError:
                    pass  # mail supprimé depuis
                else:
                    self.report.reposted[label_id] += 1
                with self.db.transaction():
                    self.db.confirm_intents(message_id)
            log.info(
                "Label %s reposé sur %d mail(s) après sa suppression dans Gmail.",
                label_id,
                self.report.reposted[label_id],
            )
        with self.db.transaction():
            self.db.set_state(REPOST_STATE, "[]")

    def _reconcile(self, in_scope: set[str]) -> None:
        """Intentions d'un passage interrompu (correction 1) : chaque mail concerné est remis
        d'accord avec Gmail. Ce que Gmail porte vraiment fait foi pour les labels que le
        programme voulait écrire ; rien n'est compté comme une correction."""
        pending = self.db.pending_intents()
        if not pending:
            return
        tracked = self.tracked
        by_gmail_id = {gmail_id: label_id for label_id, gmail_id in self.gmail_ids.items()}
        for message_id, items in pending.items():
            if message_id in in_scope:
                now = self.present.get(message_id, set())
            else:
                try:
                    gmail_now = self.box.get_label_ids(message_id)
                    now = {by_gmail_id[g] for g in gmail_now if g in by_gmail_id}
                except GmailNotFoundError:
                    with self.db.transaction():
                        self.db.confirm_intents(message_id)
                    continue
            applied = self.db.applied_labels(message_id)
            locked_present = {i for i, value in self.db.locks(message_id).items() if value}
            for label_id, action in items:
                if action == "resync":
                    applied = ((now & tracked) - locked_present) | (applied - tracked)
                elif action == "add" and label_id not in now:
                    applied.discard(label_id)
                elif action == "remove" and label_id in now:
                    applied.add(label_id)
            with self.db.transaction():
                self.db.save_applied(message_id, applied)
                self.db.confirm_intents(message_id)
            self.report.reconciled += 1
            log.info("Écriture interrompue sur %s : base remise d'accord avec Gmail.", message_id)

    # ------------------------------------------------------------------ passage

    def run(
        self,
        messages: Iterable[tuple[str, str]],
        progress: Callable[[], None] | None = None,
    ) -> RunReport:
        records = self.db.messages()
        applied = self.db.all_applied_labels()
        locks = self.db.all_locks()
        # Les nouveaux mails d'abord : ils passent avant le travail de fond (plafonds).
        messages = sorted(
            messages,
            key=lambda item: item[0] in records and records[item[0]].status == "done",
        )
        consecutive = 0
        jev_consecutive = 0
        for message_id, thread_id in messages:
            calls_before = self.report.jev_calls
            try:
                self._process(
                    message_id,
                    thread_id,
                    records.get(message_id),
                    applied.get(message_id, set()),
                    locks.get(message_id, {}),
                )
                consecutive = 0
                if self.report.jev_calls > calls_before:
                    jev_consecutive = 0
            except GmailQuotaError as exc:
                self.report.stopped = str(exc)
                log.error("%s", exc)
                break
            except STOPPING_ERRORS:
                raise
            except GmailNotFoundError:
                self.report.skipped += 1
            except (JevError, EngineError) as exc:
                # Jev en panne ou réponse mal formée : le mail reste en attente (jamais en
                # 🤔 To Review) et sera noté plus tard. Le passage continue sans Jev au-delà
                # de quelques échecs d'affilée : il reste réussi.
                self.report.errors.append((message_id, str(exc)))
                self.report.jev_failures += 1
                log.error("Jev n'a pas pu noter %s : %s", message_id, exc)
                with self.db.transaction():
                    self.db.add_message(message_id, thread_id, None)
                    self.db.mark_error(message_id, str(exc), keep_pending=True)
                jev_consecutive += 1
                if jev_consecutive >= MAX_CONSECUTIVE_ERRORS and not self._jev_down:
                    self._jev_down = True
                    log.error(
                        "%d échecs de Jev d'affilée : plus d'appel à Jev pendant ce passage, "
                        "les mails à noter attendent le suivant.",
                        jev_consecutive,
                    )
            except GmailError as exc:
                self.report.errors.append((message_id, str(exc)))
                log.error("Erreur sur %s : %s", message_id, exc)
                with self.db.transaction():
                    self.db.add_message(message_id, thread_id, None)
                    self.db.mark_error(message_id, str(exc))
                consecutive += 1
                if consecutive >= MAX_CONSECUTIVE_ERRORS:
                    self.report.stopped = (
                        f"{consecutive} erreurs d'affilée : passage arrêté, Gmail ou Jev semble "
                        "indisponible. Le prochain passage reprendra."
                    )
                    log.error("%s", self.report.stopped)
                    break
            if progress:
                progress()
        if self.report.stopped is None:
            # Photo de la base pour le passage suivant (la corbeille ; les labels posés et
            # les verrous sont déjà enregistrés mail par mail).
            with self.db.transaction():
                self.db.save_trash_photo(self.trash)
        self.report.spend = self.db.month_spend(self._month)
        for reason, count in sorted(self.report.deferred.items()):
            log.warning("%d mail(s) laissé(s) pour plus tard (%s)", count, reason)
        return self.report

    def _jev_gate(self, message_id: str, new: bool) -> str | None:
        """Raison de ne pas envoyer ce mail à Jev maintenant, ou None s'il peut l'être."""
        if not (self.force or self._missing_questions(message_id)):
            return None  # réponses déjà à jour : pas d'appel à Jev
        if self._jev_down:
            return "jev_down"
        limits = self.config.limits
        if self.report.jev_mails >= limits.jev_mails_per_pass:
            return "per_pass"
        spend = self._spend_now
        if new and spend.hard_cap_reached(limits):
            return "hard_cap"
        if not new and spend.budget_reached(limits):
            return "budget"
        return None

    def _gestures(
        self,
        message_id: str,
        thread_id: str,
        record: MessageRecord | None,
        present: set[str],
        applied: set[str],
        locks: dict[str, bool],
    ) -> _Gestures:
        """Gestes d'Alexis sur ce mail depuis le passage précédent."""
        first_time = record is None or record.status != "done"
        internal_date = record.internal_date if record is not None else None
        result = _Gestures(locks=dict(locks), base=set(applied))
        for label_id in sorted(self.tracked):
            is_present = label_id in present
            if label_id in locks:
                if locks[label_id] == is_present:
                    continue
                if (
                    label_id == REPLY_LABEL_ID
                    and not is_present
                    and self._replied_after(thread_id, internal_date)
                ):
                    # Retiré après avoir répondu : « répondu ». L'acceptation reste.
                    del result.locks[label_id]
                    result.answered.append(label_id)
                    continue
                previous = self.db.active_correction(message_id, label_id)
                if previous is not None and previous[1] == (
                    "added" if locks[label_id] else "removed"
                ):
                    # Geste défait : comme si Alexis n'y avait jamais touché.
                    del result.locks[label_id]
                    result.cancelled.append((label_id, previous[0]))
                    if is_present:
                        result.base.add(label_id)
                    continue
                result.locks[label_id] = is_present
                result.corrections.append((label_id, "added" if is_present else "removed"))
            elif label_id in applied and not is_present:
                result.base.discard(label_id)
                if label_id == REPLY_LABEL_ID and self._replied_after(thread_id, internal_date):
                    result.answered.append(label_id)
                    continue
                result.locks[label_id] = False
                result.corrections.append((label_id, "removed"))
            elif label_id not in applied and is_present:
                result.locks[label_id] = True
                if not first_time:
                    result.corrections.append((label_id, "added"))
                # Avant le premier traitement : gardé et verrouillé, mais pas appris (spec v2).
        return result

    def _process(
        self,
        message_id: str,
        thread_id: str,
        record: MessageRecord | None,
        applied: set[str],
        locks: dict[str, bool],
    ) -> None:
        tracked = self.tracked
        present = self.present.get(message_id, set()) & tracked
        report = self.report

        # 0. Mails d'Alexis : jamais triés, leurs labels restent tels quels.
        if self._is_own(message_id, record):
            report.own += 1
            return

        # Plafonds de coût : un mail qui doit passer par Jev et ne le peut pas maintenant est
        # laissé tel quel, gestes compris : la photo suivante les retrouvera.
        first_time = record is None or record.status != "done"
        reason = self._jev_gate(message_id, new=first_time)
        if reason is not None:
            report.deferred[reason] += 1
            return

        # 1. Gestes d'Alexis : écart entre la photo de Gmail et celle de la base.
        rules_before = self.db.applied_rules(message_id) if record is not None else {}
        gestures = self._gestures(message_id, thread_id, record, present, applied, locks)

        # 2. Réponses de Jev, puis règles.
        classified = self._classify(
            message_id, thread_id, force=self.force, kind="new" if first_time else "background"
        )
        if classified is not None and classified.calls:
            report.jev_mails += 1
            self._spend_now = self.db.month_spend(self._month)
        if classified is None:
            report.skipped += 1
            return
        if classified.own:
            report.own += 1
            return
        internal_date = (
            classified.message.internal_date
            if classified.message is not None
            else (record.internal_date if record is not None else None)
        )
        probabilities = classified.probabilities
        decision = self._decide(probabilities, thread_id, gestures.locks, internal_date)

        # 3. Écart à combler dans Gmail.
        desired = set(decision.labels) & tracked
        base = gestures.base
        if REPLY_LABEL_ID in tracked and REPLY_LABEL_ID not in gestures.locks:
            if REPLY_LABEL_ID in present and REPLY_LABEL_ID in base:
                if REPLY_LABEL_ID not in desired:
                    if self._replied_after(thread_id, internal_date):
                        gestures.answered.append(REPLY_LABEL_ID)
                    else:
                        desired.add(REPLY_LABEL_ID)  # un recalcul ne retire jamais To Reply
            elif REPLY_LABEL_ID in desired and self._too_old(internal_date):
                desired.discard(REPLY_LABEL_ID)
        add = desired - present
        remove = (present & base) - desired
        locked_present = {i for i, value in gestures.locks.items() if value}
        new_applied = (desired - locked_present) | (base - tracked)
        rules = {
            i: rule
            for i in new_applied
            if (rule := decision.rules.get(i) or rules_before.get(i)) is not None
        }

        clean_text: str | None = None
        if gestures.corrections:
            # Texte nettoyé, celui envoyé à Jev (correction 6) : gardé avec la correction.
            message = classified.message or self.box.get_message(message_id)
            clean_text = json.dumps(
                self._state(message, self._thread(thread_id)), ensure_ascii=False
            )

        with self.db.transaction():
            if record is None and classified.message is None:
                self.db.add_message(message_id, thread_id, None)
            for label_id in sorted(set(locks) | set(gestures.locks)):
                if label_id not in gestures.locks:
                    self.db.delete_lock(message_id, label_id)
                elif locks.get(label_id) != gestures.locks[label_id]:
                    self.db.set_lock(message_id, label_id, gestures.locks[label_id])
            for label_id, action in gestures.corrections:
                self.db.record_correction(
                    message_id,
                    label_id,
                    action,  # type: ignore[arg-type]
                    probability=self._probability(probabilities, label_id),
                    question_fingerprint=self._question_fingerprint(label_id),
                    rule=rules_before.get(label_id),  # type: ignore[arg-type]
                    types_fingerprint=self.fingerprints.get(TYPE_QUESTION),
                    clean_text=clean_text,
                )
            for _, correction_id in gestures.cancelled:
                self.db.cancel_correction(correction_id)
            self.db.save_decision(
                message_id,
                new_applied,
                rules_fingerprint=self.config.rules_fingerprint(),
                review_reasons=decision.review_reasons,
                rules=rules,
            )
            if add or remove:
                self.db.add_intents(message_id, add, remove)

        if add or remove:
            self.box.modify_labels(
                message_id,
                [self.gmail_ids[i] for i in sorted(add)],
                [self.gmail_ids[i] for i in sorted(remove)],
            )
            with self.db.transaction():
                self.db.confirm_intents(message_id)

        # 4. Bilan et journal (identifiants seulement, jamais le contenu du mail).
        report.total += 1
        if first_time:
            report.new += 1
        if classified.calls:
            report.asked += 1
            report.jev_calls += classified.calls
            report.input_tokens += classified.input_tokens
        report.label_counts.update(desired)
        if not desired:
            report.no_label += 1
        elif desired == {REVIEW_LABEL_ID}:
            report.review_only += 1
        for doubt in decision.doubts:
            report.doubts["type" if doubt.family == "type" else doubt.label_id] += 1
        for label_id, action in gestures.corrections:
            report.corrections.append((message_id, label_id, action))
            log.info("Correction manuelle sur %s : %s %s", message_id, label_id, action)
        for label_id, _ in gestures.cancelled:
            report.cancelled.append((message_id, label_id))
            log.info("Geste annulé sur %s : %s (correction effacée)", message_id, label_id)
        if gestures.answered:
            report.answered += 1
            log.info("✉️ To Reply retiré sur %s : Alexis a répondu", message_id)
        if add or remove:
            report.changed += 1
            report.added.update(add)
            report.removed.update(remove)
            log.info(
                "%s : + %s / - %s",
                message_id,
                ", ".join(sorted(add)) or "rien",
                ", ".join(sorted(remove)) or "rien",
            )
        if decision.review_reasons and (classified.calls or add or remove):
            log.info("Doutes sur %s : %s", message_id, " ; ".join(decision.review_reasons))
        if self.keep_rows:
            self._changes.append(
                _Change(
                    message_id,
                    decision,
                    probabilities,
                    frozenset(add),
                    frozenset(remove),
                    classified.message,
                )
            )

    def _too_old(self, internal_date: int | None) -> bool:
        """Mail reçu il y a plus de `reply_max_age_days` jours (date de réception Gmail)."""
        return reply_too_old(self.config, internal_date, _now())

    def _probability(
        self, probabilities: Mapping[str, Mapping[str, float]], label_id: str
    ) -> float | None:
        label = self.config.by_id.get(label_id)
        if label is None:
            return None
        if label.family == "type":
            return probabilities[TYPE_QUESTION].get(label_id)
        if label_id in probabilities:
            return probabilities[label_id].get("yes")
        return None

    def _question_fingerprint(self, label_id: str) -> str | None:
        label = self.config.by_id.get(label_id)
        if label is None:
            return None
        if label.family == "type":
            return self.fingerprints.get(TYPE_QUESTION)
        return self.fingerprints.get(label_id)

    def rows(self, *, changed_only: bool = True) -> list[Row]:
        """Lignes du CSV (avec `keep_rows`) : les en-têtes manquants sont lus dans Gmail."""
        rows = []
        for change in self._changes:
            if changed_only and not (change.added or change.removed):
                continue
            headers = (
                change.message.headers
                if change.message is not None
                else self.box.get_headers(change.message_id, ["From", "Subject", "Date"])
            )
            rows.append(
                Row(
                    message_id=change.message_id,
                    date=str(headers.get("Date") or ""),
                    sender=str(headers.get("From") or ""),
                    subject=str(headers.get("Subject") or ""),
                    decision=change.decision,
                    probabilities=change.probabilities,
                    added=tuple(sorted(change.added)),
                    removed=tuple(sorted(change.removed)),
                )
            )
        return rows


# ------------------------------------------------------------- 🤔 To Review


def _option_name(config: Config, option: str) -> str:
    return "aucun type" if option == NONE_OPTION else config.by_id[option].name


def _top(scores: dict[str, float], count: int) -> list[tuple[str, float]]:
    return sorted(scores.items(), key=lambda item: -item[1])[:count]


def mail_notes(config: Config, row: Row) -> list[Note]:
    """Doutes du mail et, s'il n'a aucun repère, ce qui s'en approchait le plus.

    Seule l'absence de repère envoie le mail en 🤔 To Review ; un doute laisse simplement le
    label non posé.
    """
    types_settings = config.settings.types
    types = row.probabilities[TYPE_QUESTION]
    notes = []
    for doubt in row.decision.doubts:
        if doubt.family == "type":
            ranking = " · ".join(f"{_option_name(config, o)} {p:.2f}" for o, p in _top(types, 3))
            notes.append(
                Note(
                    TYPE_DOUBT,
                    f"type incertain : {ranking} (seuil {types_settings.primary_min:.2f}, "
                    f"ou {types_settings.primary_pair_sum:.2f} pour deux types)",
                )
            )
        else:
            label = config.by_id[doubt.label_id]
            notes.append(
                Note(
                    f"doubt:{label.id}",
                    f"doute sur {label.name} : {doubt.probability:.2f} "
                    f"(posé à partir de {config.threshold_for(label):.2f})",
                )
            )
    if row.decision.no_landmark:
        best, best_p = _top(types, 1)[0]
        landmarks = {
            label.id: row.probabilities[label.id]["yes"]
            for label in config.yes_no_labels
            if label.family in ("domain", "cleanup")
        }
        near = " · ".join(f"{config.by_id[i].name} {p:.2f}" for i, p in _top(landmarks, 3))
        notes.append(
            Note(
                NO_LANDMARK,
                f"aucun repère : meilleur type {_option_name(config, best)} {best_p:.2f} ; "
                f"meilleurs domaines/nettoyage {near}",
            )
        )
    return notes


def note_title(config: Config, key: str) -> str:
    """Intitulé d'un groupe de notes, avec le seuil en jeu."""
    settings = config.settings
    if key == TYPE_DOUBT:
        return (
            f"Type incertain (sous {settings.types.primary_min:.2f}, "
            f"ni deux types à {settings.types.primary_pair_sum:.2f})"
        )
    if key == NO_LANDMARK:
        return "Aucun repère (ni type, ni domaine, ni nettoyage)"
    label = config.by_id[key.removeprefix("doubt:")]
    return (
        f"Doute sur {label.name} "
        f"({settings.doubt_min:.2f} ≤ score < {config.threshold_for(label):.2f})"
    )


@dataclass(frozen=True)
class NoteCount:
    key: str
    mails: int
    in_review: int
    """Parmi ces mails, ceux qui partent en 🤔 To Review (faute de repère)."""


def notes_summary(config: Config, rows: Iterable[Row]) -> list[NoteCount]:
    """Nombre de mails par doute ou absence de repère, du plus fréquent au moins fréquent."""
    mails: Counter[str] = Counter()
    in_review: Counter[str] = Counter()
    for row in rows:
        keys = {note.key for note in mail_notes(config, row)}
        mails.update(keys)
        if row.in_review:
            in_review.update(keys)
    return [NoteCount(key, count, in_review[key]) for key, count in mails.most_common()]


def default_csv_path(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return Path(f"dry-run-{stamp}.csv")


# ======================================================= aperçu de la synchronisation


class ReadOnlyGmail:
    """Gmail en lecture seule, pour l'aperçu de la synchronisation : chaque écriture est
    notée, jamais faite. Un label qui serait créé reçoit un identifiant fictif, qu'aucun mail
    ne porte."""

    PREFIX = "aperçu:"

    def __init__(self, box: Gmail):
        self._box = box
        self.writes: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
        self._simulated: dict[str, set[str]] = {}
        """Label fictif → mails sur lesquels il serait posé (label supprimé à recréer)."""

    def __getattr__(self, name: str) -> Any:
        return getattr(self._box, name)

    def list_messages(
        self,
        query: str | None = None,
        limit: int | None = None,
        *,
        label_ids: Sequence[str] | None = None,
        include_spam_trash: bool = False,
    ) -> Iterator[tuple[str, str]]:
        if label_ids and any(i.startswith(self.PREFIX) for i in label_ids):
            wanted = set.intersection(*(self._simulated.get(i, set()) for i in label_ids))
            return iter([(message_id, "") for message_id in sorted(wanted)])
        return self._box.list_messages(
            query, limit, label_ids=label_ids, include_spam_trash=include_spam_trash
        )

    def modify_labels(self, message_id: str, add: Sequence[str], remove: Sequence[str]) -> None:
        self.writes.append((message_id, tuple(add), tuple(remove)))
        for label_id in add:
            if label_id.startswith(self.PREFIX):
                self._simulated.setdefault(label_id, set()).add(message_id)

    def create_label(self, name: str, **kwargs: Any) -> GmailLabelInfo:
        return GmailLabelInfo(id=f"{self.PREFIX}{name}", name=name)

    def rename_label(self, label_id: str, name: str) -> None:
        return None

    def delete_label(self, label_id: str) -> None:
        return None


def preview_sync(
    box: Gmail,
    client: JevClient,
    db: Database,
    config: Config,
    query: str | None,
    limit: int | None,
    *,
    user_addresses: Iterable[str] = (),
) -> RunReport:
    """Ce que ferait un vrai passage (labels, intentions, corrections, gestes annulés, To Reply,
    mails d'Alexis), sans rien écrire : ni dans Gmail, ni dans la base. Le passage tourne sur
    une copie de la base, jetée ensuite, avec Gmail en lecture seule."""
    with tempfile.TemporaryDirectory(prefix="mailsort-apercu-") as tmp:
        copy = Path(tmp) / "apercu.db"
        db.copy_to(copy)
        with Database.open(copy) as scratch:
            runner = Runner(
                ReadOnlyGmail(box),  # type: ignore[arg-type]
                client,
                scratch,
                config,
                user_addresses=user_addresses,
            )
            report = runner.run(runner.prepare(query, limit))
    return report
