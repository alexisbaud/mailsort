"""Dossiers Claude : corriger une description quand plusieurs expéditeurs prouvent qu'elle est
mauvaise (spec v2, « Incohérences répétées : ajustement des descriptions par Claude » ; plan J3,
phase 3.5).

Cycle d'un dossier, à la fin de chaque vrai passage :

1. **Détection** (3.5.1) : à partir de 2 expéditeurs incohérents sur un label (que le mail
   corrigé le plus proche ne règle pas), ou d'un expéditeur seul avec au moins 4 corrections
   qui se croisent (« note seulement »), un dossier est mis en attente, seulement si les
   corrections ont changé depuis le dossier précédent (ou le dernier rollback).
2. **Appel** (3.5.2) : au plus un appel par label tous les 7 jours, dans le budget Claude du
   mois. Le dossier est reconstruit au moment de l'appel. Un échec le laisse dans la file.
3. **Contrôles** (3.5.3) : une réponse hors des règles est rejetée sans rien coûter de plus.
4. **Vérification** : Jev note les mails corrigés avec l'ancienne version et la proposition,
   dans le même passage, et tous les mails concernés avec la proposition. Elle peut s'étaler
   sur plusieurs passages (plafonds de Jev) et n'est jugée qu'une fois complète.
5. **Décision** : adoptée seulement si elle est juste sur plus de mails corrigés, si aucun
   mail juste ne devient faux, et si elle change peu de mails non corrigés. Adoptée, ses
   notes de Jev deviennent définitives, sans nouvel appel.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape, quoteattr

from mailsort.budget import month_key
from mailsort.claude import (
    NOTE_ONLY_RULE,
    SYSTEM_PROMPT,
    ClaudeAnswer,
    ClaudeAuthError,
    ClaudeClient,
    ClaudeError,
    ClaudeRefusal,
)
from mailsort.config import SECONDARY_TYPE_QUESTION, TYPE_QUESTION, Config, Label
from mailsort.db import Dossier, VerificationItem
from mailsort.engine import JevAnswers, decide, secondary_request
from mailsort.gmail import GmailNotFoundError, is_excluded
from mailsort.jev import JevError, ask, ask_secondary
from mailsort.learning import Knowledge, LearningData, Point, ThresholdEntry, domain_key
from mailsort.senders import Sender
from mailsort.versions import Learned, QuestionFingerprints, base_fingerprint, with_descriptions

if TYPE_CHECKING:
    from mailsort.sorter import Runner

log = logging.getLogger("mailsort")

FAILURES_STATE = "claude_failures"
"""Échecs d'affilée de l'appel à Claude (alerte `claude-down`)."""
ROLLBACK_STATE = "dossier_rollback:{label}"
"""Empreinte des corrections au moment d'un rollback : pas de réouverture sans nouvelles
corrections."""
CHARS_PER_TOKEN = 4
"""Estimation pour couper le texte d'un mail à `claude_dossier_max_tokens_per_mail`."""


def _hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def _now() -> datetime:
    return datetime.now(UTC)


# ===================================================================== détection


@dataclass(frozen=True)
class Opening:
    """Un dossier à mettre en attente (ou à reconstruire) pour un label."""

    label_id: str
    kind: str
    """`label` (description et notes) ou `note_only` (une note pour un expéditeur seul)."""
    sender: str | None
    entries: tuple[ThresholdEntry, ...]
    """Expéditeurs incohérents qui comptent."""
    fingerprint: str


def corrections_fingerprint(points: Iterable[Point]) -> str:
    return _hash(sorted([p.correction_id, p.accepted] for p in points))


def detect(knowledge: Knowledge, config: Config) -> list[Opening]:
    """Labels qui méritent un dossier d'après ce qui est appris maintenant."""
    settings = config.claude
    openings = []
    for label_id in sorted({e.label_id for e in knowledge.incoherent_entries()}):
        counted = [
            e
            for e in knowledge.incoherent_entries(label_id)
            if not knowledge.resolved_by_neighbors(e)
        ]
        points = [p for p in knowledge.usable if p.label_id == label_id]
        if len({e.sender for e in counted}) >= settings.min_senders:
            openings.append(
                Opening(label_id, "label", None, tuple(counted), corrections_fingerprint(points))
            )
            continue
        alone = [e for e in counted if e.corrections >= settings.note_only_min_corrections]
        if alone:
            entry = max(alone, key=lambda e: (e.corrections, e.sender))
            mine = [p for p in points if knowledge._matches(entry, p.sender)]
            openings.append(
                Opening(
                    label_id,
                    "note_only",
                    entry.sender,
                    (entry,),
                    corrections_fingerprint(mine),
                )
            )
    return openings


# ===================================================================== dossier


@dataclass
class Email:
    message_id: str
    sender: str
    status: str
    """`incoherent` (mail d'un expéditeur incohérent) ou `reference`."""
    score: float | None
    accepted: bool
    subject: str
    text: str


def mail_text(state: Mapping[str, Any], max_chars: int) -> tuple[str, str]:
    """Objet et texte d'un mail à partir de l'état envoyé à Jev, coupé à `max_chars`."""
    subject = str(state.get("subject") or "")
    lines = [
        f"{key}: {value}"
        for key, value in state.items()
        if key not in ("subject", "body", "user") and value not in (None, "", [], {})
    ]
    body = state.get("body")
    if isinstance(body, Mapping):
        body = body.get("text")
    if body:
        lines.append(str(body))
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + " […]"
    return subject, text


def build_dossier(
    config: Config,
    learned: Learned,
    label: Label,
    kind: str,
    senders: Iterable[str],
    emails: Iterable[Email],
) -> str:
    """Message utilisateur envoyé à Claude : tout ce qui vient des mails est balisé et
    échappé, pour rester des données."""
    notes = learned.notes.get(label.id, {})
    out = [
        f"<label id={quoteattr(label.id)} family={quoteattr(label.family)} kind={quoteattr(kind)}>"
    ]
    out.append(f"  <current_description>{escape(label.description)}</current_description>")
    out.append("  <current_sender_notes>")
    for sender, note in sorted(notes.items()):
        out.append(f"    <note sender={quoteattr(sender)}>{escape(note)}</note>")
    out.append("  </current_sender_notes>")
    out.append("</label>")
    out.append("<family_descriptions>")
    for other in config.labels:
        if other.family == label.family and other.id != label.id and other.enabled:
            out.append(f"  <label id={quoteattr(other.id)}>{escape(other.description)}</label>")
    if label.family == "type":
        out.append(
            f'  <label id="none_of_the_above">{escape(config.settings.types.none_description)}'
            "</label>"
        )
    out.append("</family_descriptions>")
    out.append("<senders>")
    for sender in senders:
        out.append(f'  <sender key={quoteattr(sender)} status="incoherent"/>')
    out.append("</senders>")
    out.append("<emails>")
    for email in emails:
        score = "" if email.score is None else f"{email.score:.2f}"
        decision = "accepted" if email.accepted else "refused"
        out.append(
            f"  <email id={quoteattr(email.message_id)} sender={quoteattr(email.sender)}"
            f" status={quoteattr(email.status)} score={quoteattr(score)}"
            f" user_decision={quoteattr(decision)}>"
        )
        out.append(f"    <subject>{escape(email.subject)}</subject>")
        out.append(f"    <text>{escape(email.text)}</text>")
        out.append("  </email>")
    out.append("</emails>")
    return "\n".join(out)


# ===================================================================== contrôles

# fmt: off
_FRENCH = frozenset({
    "le", "la", "les", "des", "du", "une", "est", "pour", "avec", "dans", "qui", "que", "pas",
    "sur", "cette", "sont", "aux", "ou", "mais", "ces", "leur", "être", "vos", "votre", "nous",
    "vous",
})
_ENGLISH = frozenset({
    "the", "of", "and", "to", "is", "for", "with", "in", "from", "that", "not", "or", "an", "are",
    "by", "on", "about", "this", "these", "its", "any", "such", "as", "be",
})
# fmt: on
_URL = re.compile(r"(https?://|www\.)", re.IGNORECASE)
_EMAIL = re.compile(r"\S+@\S+")


def looks_english(text: str) -> bool:
    words = re.findall(r"[a-zà-ÿœæç']+", text.lower())
    if not words:
        return False
    accented = sum(1 for c in text if c in "àâäéèêëîïôöùûüçœæ")
    english = sum(w in _ENGLISH for w in words)
    french = sum(w in _FRENCH for w in words)
    return (
        accented <= max(1, len(text) // 200) and english >= french and (english or len(words) < 6)
    )


def sentence_count(text: str) -> int:
    return len([s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()])


def forbidden_names(senders: Iterable[Sender | None], consumer_domains: Iterable[str]) -> set[str]:
    """Ce qu'une description générique ne doit pas contenir : domaines, noms de domaine sans
    extension et noms affichés des expéditeurs du dossier."""
    names: set[str] = set()
    for sender in senders:
        if sender is None:
            continue
        for domain in {sender.domain, domain_key(sender, consumer_domains)}:
            if domain and "@" not in domain:
                names.add(domain)
                stem = domain.split(".")[0]
                if len(stem) >= 3:
                    names.add(stem)
        if sender.name and len(sender.name) >= 3:
            names.add(sender.name)
    return {n.casefold() for n in names}


def check_proposal(
    proposal: Mapping[str, Any],
    *,
    kind: str,
    senders: Iterable[str],
    forbidden: Iterable[str],
) -> str | None:
    """Raison de rejeter la réponse de Claude, ou None si elle passe les contrôles."""
    description = proposal.get("description")
    notes = proposal.get("sender_notes")
    if (
        not (description is None or isinstance(description, str))
        or not isinstance(notes, list)
        or not isinstance(proposal.get("reasoning"), str)
        or any(
            not isinstance(n, Mapping)
            or not isinstance(n.get("sender"), str)
            or not isinstance(n.get("note"), str)
            for n in notes
        )
    ):
        return "réponse hors du format attendu"
    if description is not None and not description.strip():
        description = None
    if kind == "note_only" and description is not None:
        return "nouvelle description dans un dossier « note seulement »"
    if description is not None:
        if not looks_english(description):
            return "description qui n'est pas en anglais"
        head, sep, tail = description.partition("Not:")
        if not sep or not head.strip() or not tail.strip():
            return "description sans la structure « ce que le label contient, puis Not: … »"
        if _URL.search(description) or _EMAIL.search(description):
            return "URL ou adresse mail dans la description"
        lowered = description.casefold()
        for name in sorted(forbidden):
            if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", lowered):
                return f"description qui nomme un expéditeur du dossier ({name})"
    allowed = set(senders)
    seen = set()
    for item in notes:
        sender, note = item["sender"], item["note"].strip()
        if sender not in allowed:
            return f"note pour un expéditeur absent du dossier ({sender})"
        if sender in seen:
            return f"deux notes pour le même expéditeur ({sender})"
        seen.add(sender)
        if not note:
            return f"note vide pour {sender}"
        if not looks_english(note):
            return f"note pour {sender} qui n'est pas en anglais"
        if sentence_count(note) > 2:
            return f"note pour {sender} de plus de 2 phrases"
    return None


# ===================================================================== vérification


def posted_types(
    config: Config, probabilities: Mapping[str, Mapping[str, float]]
) -> frozenset[str]:
    """Types posés par les règles par défaut (sans rien d'appris)."""
    primary = dict(probabilities[TYPE_QUESTION])
    yes_no = {lb.id: 0.0 for lb in config.yes_no_labels}
    secondary = probabilities.get(SECONDARY_TYPE_QUESTION)
    request = secondary_request(config, primary)
    if request is None or secondary is None or set(secondary) != set(request.options):
        secondary = None
    try:
        labels = decide(
            config, JevAnswers(primary=primary, yes_no=yes_no, secondary=secondary)
        ).labels
    except ValueError:
        labels = decide(config, JevAnswers(primary=primary, yes_no=yes_no, secondary=None)).labels
    return frozenset(labels & {t.id for t in config.types})


def is_posted(
    config: Config, label: Label, probabilities: Mapping[str, Mapping[str, float]]
) -> bool | None:
    """Le label est-il posé par les règles par défaut ? None : note absente."""
    if label.family == "type":
        if TYPE_QUESTION not in probabilities:
            return None
        return label.id in posted_types(config, probabilities)
    if label.id not in probabilities:
        return None
    return probabilities[label.id]["yes"] >= config.threshold_for(label)


def family_signature(
    config: Config, label: Label, probabilities: Mapping[str, Mapping[str, float]]
) -> Any:
    """Ce qui compte pour l'effet sur un mail non corrigé : les types posés, ou le label."""
    if label.family == "type":
        if TYPE_QUESTION not in probabilities:
            return None
        return posted_types(config, probabilities)
    return is_posted(config, label, probabilities)


def describe_change(label: Label, before: Any, after: Any) -> str:
    """« +health », ou pour les types « +payments -deliveries »."""
    if label.family == "type":
        added = sorted(set(after or ()) - set(before or ()))
        removed = sorted(set(before or ()) - set(after or ()))
        return " ".join([f"+{i}" for i in added] + [f"-{i}" for i in removed])
    return f"{'+' if after else '-'}{label.id}"


@dataclass
class Verdict:
    right_old: int = 0
    right_new: int = 0
    became_wrong: list[str] = field(default_factory=list)
    corrected: int = 0
    uncorrected: int = 0
    changed: int = 0
    changed_mails: list[tuple[str, str]] = field(default_factory=list)
    """Mails non corrigés dont les labels changeraient : (mail, « +health », « -payments »…)."""

    def as_dict(self) -> dict[str, object]:
        return {
            "corrected": self.corrected,
            "right_old": self.right_old,
            "right_new": self.right_new,
            "became_wrong": self.became_wrong,
            "uncorrected": self.uncorrected,
            "changed": self.changed,
            "changed_mails": [m for m, _ in self.changed_mails[:50]],
        }

    def refusal(self, config: Config) -> str | None:
        settings = config.claude
        if self.right_new <= self.right_old:
            return f"pas plus de mails corrigés justes ({self.right_new} contre {self.right_old})"
        if self.became_wrong:
            return f"{len(self.became_wrong)} mail(s) juste(s) deviendraient faux"
        if self.uncorrected and self.changed >= settings.max_impact_ratio * self.uncorrected:
            return (
                f"{self.changed} mails non corrigés changés sur {self.uncorrected} "
                f"(limite {settings.max_impact_ratio:.0%})"
            )
        if self.changed >= settings.max_impact_mails:
            return f"{self.changed} mails non corrigés changés (limite {settings.max_impact_mails})"
        return None


# ===================================================================== en passage


@dataclass
class Rehearsal:
    """Dossier joué à blanc (`mailsort learned propose`) : rien n'est enregistré."""

    label_id: str
    kind: str
    senders: list[str]
    mails: int
    dossier: str
    answer: ClaudeAnswer | None = None
    examined: Examined | None = None
    verdict: Verdict | None = None
    refusal: str | None = None
    jev_mails: int = 0
    jev_tokens: int = 0
    complete: bool = True
    headers: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Mail → (expéditeur, objet), pour lire les mails qui changeraient."""


@dataclass(frozen=True)
class PreparedCall:
    system: str
    user: str
    kind: str
    senders: list[str]
    emails: list[Email]
    dossier_senders: list[Sender]


@dataclass(frozen=True)
class Examined:
    status: str | None
    """None : la proposition passe à la vérification ; sinon `rejected` ou `refused`."""
    reason: str | None
    description: str | None = None
    notes: dict[str, str] = field(default_factory=dict)


@dataclass
class DossierEvents:
    """Ce qui s'est passé pendant le passage, pour le bilan et les alertes."""

    queued: list[str] = field(default_factory=list)
    called: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)
    verifying: list[str] = field(default_factory=list)
    failures: int = 0
    auth_error: str | None = None
    budget_blocked: bool = False
    cost_usd: float = 0.0
    jev_mails: int = 0


class DossierWork:
    """Le travail des dossiers à la fin d'un vrai passage."""

    def __init__(
        self,
        runner: Runner,
        claude: ClaudeClient | None,
        *,
        now: Callable[[], datetime] = _now,
    ):
        self.runner = runner
        self.db = runner.db
        self.claude = claude
        self.events = DossierEvents()
        self._now = now

    # ------------------------------------------------------------ outils

    @property
    def config(self) -> Config:
        return self.runner.config

    def _knowledge(self) -> Knowledge:
        return self.runner.knowledge

    def _label_points(self, label_id: str) -> list[Point]:
        return [p for p in self._knowledge().usable if p.label_id == label_id]

    def _state(self, message_id: str) -> dict[str, Any] | None:
        """État du mail envoyé à Jev : celui gardé avec une correction, sinon lu dans Gmail."""
        text = self.db.latest_correction_text(message_id)
        if text is not None:
            return json.loads(text)
        record = self.db.get_message(message_id)
        if record is None:
            return None
        try:
            message = self.runner.box.get_message(message_id)
        except GmailNotFoundError:
            return None
        if is_excluded(message):
            return None
        return self.runner._state(message, self.runner._thread(record.thread_id))

    # ------------------------------------------------------------ 1. détection

    def run(self) -> DossierEvents:
        self.detect_and_queue()
        self.call_due()
        self.verify()
        return self.events

    def detect_and_queue(self) -> None:
        for opening in detect(self._knowledge(), self.config):
            if not self._fresh(opening):
                continue
            with self.db.transaction():
                dossier_id, new = self.db.queue_dossier(
                    opening.label_id, opening.kind, opening.sender, opening.fingerprint
                )
            if new:
                self.events.queued.append(opening.label_id)
                senders = ", ".join(e.sender for e in opening.entries)
                log.info(
                    "Dossier Claude n°%d mis en attente pour %s (%s) : expéditeurs incohérents %s.",
                    dossier_id,
                    opening.label_id,
                    "note seulement" if opening.kind == "note_only" else "description",
                    senders,
                )

    def _fresh(self, opening: Opening) -> bool:
        """Les corrections ont changé depuis le dossier précédent et depuis un rollback."""
        if self.db.get_state(ROLLBACK_STATE.format(label=opening.label_id)) == opening.fingerprint:
            return False
        previous = [d for d in self.db.dossiers(opening.label_id) if d.status not in ("queued",)]
        if previous and previous[-1].corrections_fingerprint == opening.fingerprint:
            return False
        return not any(d.status == "verifying" for d in previous)

    # ------------------------------------------------------------ 2. appel

    def call_due(self) -> None:
        queued = [d for d in self.db.dossiers() if d.status == "queued"]
        if not queued:
            return
        settings = self.config.claude
        for dossier in queued:
            last = self._last_call(dossier.label_id)
            if last is not None and self._now() - last < timedelta(
                days=settings.days_between_calls
            ):
                continue  # 7 jours entre deux appels pour ce label : le dossier attend
            if self.claude is None:
                log.info(
                    "Dossier Claude n°%d en attente : ANTHROPIC_API_KEY absente, pas d'appel.",
                    dossier.id,
                )
                return
            spend = self.db.month_spend(month_key(self._now().timestamp()))
            if spend.claude >= self.config.limits.claude_monthly_budget_usd:
                self.events.budget_blocked = True
                log.warning(
                    "Budget Claude du mois atteint (%.2f $) : dossier n°%d en attente.",
                    spend.claude,
                    dossier.id,
                )
                return
            self._call(dossier)
            if self.events.auth_error:
                return

    def _last_call(self, label_id: str) -> datetime | None:
        calls = [d.called_at for d in self.db.dossiers(label_id) if d.called_at]
        return datetime.fromisoformat(max(calls)) if calls else None

    def _call(self, dossier: Dossier) -> None:
        label = self.config.by_id.get(dossier.label_id)
        opening = next(
            (o for o in detect(self._knowledge(), self.config) if o.label_id == dossier.label_id),
            None,
        )
        if label is None or opening is None:
            with self.db.transaction():
                self.db.update_dossier(
                    dossier.id,
                    status="rejected",
                    closed_at=self._now().isoformat(timespec="seconds"),
                    reason="plus d'incohérence au moment de l'appel",
                )
            log.info(
                "Dossier Claude n°%d clos : plus d'incohérence sur %s.",
                dossier.id,
                dossier.label_id,
            )
            return

        prepared = self.prepare(label, opening)
        senders, emails = prepared.senders, prepared.emails
        now = self._now().isoformat(timespec="seconds")
        try:
            answer = self.claude.propose(prepared.system, prepared.user)  # type: ignore[union-attr]
        except ClaudeRefusal as exc:
            self._close(dossier, opening, "rejected", str(exc), called_at=now)
            self.db_reset_failures()
            return
        except ClaudeAuthError as exc:
            self.events.auth_error = str(exc)
            self._failed()
            log.error("Dossier Claude n°%d : %s", dossier.id, exc)
            return
        except ClaudeError as exc:
            self._failed()
            log.warning(
                "Dossier Claude n°%d : appel échoué, il reste dans la file (%s).", dossier.id, exc
            )
            return
        self.db_reset_failures()
        cost = answer.cost_usd
        self.events.called.append(dossier.label_id)
        self.events.cost_usd += cost
        with self.db.transaction():
            self.db.add_spend(month_key(self._now().timestamp()), "claude", "background", cost)
            self.db.update_dossier(
                dossier.id,
                kind=opening.kind,
                sender=opening.sender,
                corrections_fingerprint=opening.fingerprint,
                called_at=now,
                proposal={**answer.proposal, "senders": senders, "model": answer.model},
                cost_usd=cost,
            )
        log.info(
            "Dossier Claude n°%d (%s) : %d mail(s) envoyés, %s, %d + %d tokens, %.4f $. Raison"
            " donnée : %s",
            dossier.id,
            dossier.label_id,
            len(emails),
            answer.model,
            answer.input_tokens,
            answer.output_tokens,
            cost,
            str(answer.proposal.get("reasoning", ""))[:500],
        )
        examined = self.examine(label, prepared, answer.proposal)
        if examined.status is not None:
            self._close(dossier, opening, examined.status, examined.reason or "")
            return
        self._start_verification(dossier.id, label, senders, examined.description, examined.notes)

    def prepare(self, label: Label, opening: Opening) -> PreparedCall:
        """Consignes et dossier à envoyer à Claude, reconstruits avec les corrections
        actuelles."""
        senders = [e.sender for e in opening.entries]
        emails, dossier_senders = self._emails(label, opening)
        user = build_dossier(self.config, self.runner.learned, label, opening.kind, senders, emails)
        system = SYSTEM_PROMPT + (NOTE_ONLY_RULE if opening.kind == "note_only" else "")
        return PreparedCall(system, user, opening.kind, senders, emails, dossier_senders)

    def examine(
        self, label: Label, prepared: PreparedCall, proposal: Mapping[str, Any]
    ) -> Examined:
        """Contrôles automatiques de la réponse, puis « rien de nouveau » éventuel."""
        consumer = self.config.learning.consumer_domains
        reason = check_proposal(
            proposal,
            kind=prepared.kind,
            senders=prepared.senders,
            forbidden=forbidden_names(prepared.dossier_senders, consumer),
        )
        if reason is not None:
            return Examined("rejected", f"réponse rejetée : {reason}")
        description = proposal.get("description") or None
        notes = {n["sender"]: n["note"].strip() for n in proposal["sender_notes"]}
        current = {
            s: n
            for s, n in self.runner.learned.notes.get(label.id, {}).items()
            if s in prepared.senders
        }
        if description is None and notes == current:
            return Examined("refused", "Claude ne propose aucun changement")
        return Examined(None, None, description, notes)

    def db_reset_failures(self) -> None:
        with self.db.transaction():
            self.db.set_state(FAILURES_STATE, "0")

    def _failed(self) -> None:
        self.events.failures += 1
        with self.db.transaction():
            count = int(self.db.get_state(FAILURES_STATE) or 0) + 1
            self.db.set_state(FAILURES_STATE, str(count))

    def _close(
        self,
        dossier: Dossier,
        opening: Opening,
        status: str,
        reason: str,
        *,
        called_at: str | None = None,
    ) -> None:
        fields: dict[str, object] = {
            "status": status,
            "reason": reason,
            "closed_at": self._now().isoformat(timespec="seconds"),
            "corrections_fingerprint": opening.fingerprint,
        }
        if called_at:
            fields["called_at"] = called_at
        with self.db.transaction():
            self.db.update_dossier(dossier.id, **fields)
        (self.events.rejected if status == "rejected" else self.events.refused).append(
            (dossier.label_id, reason)
        )
        log.warning(
            "Dossier Claude n°%d (%s) %s : %s.",
            dossier.id,
            dossier.label_id,
            "rejeté" if status == "rejected" else "refusé",
            reason,
        )

    def _emails(self, label: Label, opening: Opening) -> tuple[list[Email], list[Sender]]:
        """Mails du dossier : ceux des expéditeurs incohérents d'abord, puis des mails corrigés
        de référence, les plus récents d'abord, dans la limite de `claude_dossier_max_mails`."""
        knowledge = self._knowledge()
        limits = self.config.limits
        max_chars = limits.claude_dossier_max_tokens_per_mail * CHARS_PER_TOKEN
        raw = self._raw_notes()
        points = sorted(self._label_points(label.id), key=lambda p: p.corrected_at, reverse=True)

        def owner(point: Point) -> ThresholdEntry | None:
            return next((e for e in opening.entries if knowledge._matches(e, point.sender)), None)

        incoherent = [(p, owner(p)) for p in points if owner(p) is not None]
        references = [p for p in points if owner(p) is None] if opening.kind == "label" else []
        emails: list[Email] = []
        senders: list[Sender] = []
        seen: set[str] = set()
        for point, entry in [*incoherent, *((p, None) for p in references)]:
            if len(emails) >= limits.claude_dossier_max_mails:
                break
            if point.message_id in seen:
                continue
            state = self._state(point.message_id)
            if state is None:
                continue
            seen.add(point.message_id)
            subject, text = mail_text(state, max_chars)
            emails.append(
                Email(
                    message_id=point.message_id,
                    sender=entry.sender if entry is not None else point.domain,
                    status="incoherent" if entry is not None else "reference",
                    score=raw.get(point.correction_id, point.note),
                    accepted=point.accepted,
                    subject=subject,
                    text=text,
                )
            )
            senders.append(point.sender)
        return emails, senders

    def _raw_notes(self) -> dict[int, float]:
        """Note actuelle de Jev de chaque correction, sans conversion des refus de type."""
        return {
            row.id: row.current_probability
            for row in LearningData.load(self.db).rows
            if row.current_probability is not None
        }

    # ------------------------------------------------------------ 3. vérification

    def _versions(
        self,
        label: Label,
        description: str | None,
        notes: Mapping[str, str],
        senders: Iterable[str],
    ) -> tuple[Config, Learned]:
        """Configuration et notes avec la proposition à la place de la version en place."""
        learned = self.runner.learned
        config = (
            with_descriptions(self.config, {label.id: description}) if description else self.config
        )
        label_notes = {
            s: n for s, n in learned.notes.get(label.id, {}).items() if s not in set(senders)
        }
        label_notes.update(notes)
        all_notes = {k: dict(v) for k, v in learned.notes.items()}
        if label_notes:
            all_notes[label.id] = label_notes
        else:
            all_notes.pop(label.id, None)
        descriptions = dict(learned.descriptions)
        if description:
            descriptions[label.id] = description
        new = Learned(
            descriptions=descriptions,
            notes=all_notes,
            versions=learned.versions,
            ignored=learned.ignored,
            consumer_domains=learned.consumer_domains,
        )
        return config, new

    def _questions(self, label: Label) -> str:
        return TYPE_QUESTION if label.family == "type" else label.id

    def verification_plan(
        self,
        label: Label,
        dossier_senders: list[str],
        description: str | None,
        notes: Mapping[str, str],
    ) -> list[tuple[str, str, bool]]:
        """Mails à faire noter : corrigés (ancienne version et proposition), puis tous les
        mails touchés par la proposition (proposition seulement)."""
        senders = self.db.senders()
        _, new_learned = self._versions(label, description, notes, dossier_senders)
        old_learned = self.runner.learned

        def touched(message_id: str) -> bool:
            if description is not None:
                return True
            sender = senders.get(message_id)
            return old_learned.notes_for(sender).get(label.id) != new_learned.notes_for(sender).get(
                label.id
            )

        type_ids = {t.id for t in self.config.types}
        concerned = type_ids if label.family == "type" else {label.id}
        corrected = {p.message_id for p in self._knowledge().usable if p.label_id in concerned}
        messages = self.db.messages()
        uncorrected = [
            m
            for m in self.db.message_ids("done")
            if m not in corrected and not messages[m].from_user and touched(m)
        ]
        items = [(m, v, True) for m in sorted(corrected) if touched(m) for v in ("old", "new")]
        items += [(m, "new", False) for m in uncorrected]
        return items

    def _start_verification(
        self,
        dossier_id: int,
        label: Label,
        dossier_senders: list[str],
        description: str | None,
        notes: Mapping[str, str],
    ) -> None:
        items = self.verification_plan(label, dossier_senders, description, notes)
        question = self._questions(label)
        with self.db.transaction():
            self.db.clear_verification(dossier_id)
            self.db.add_verification_items(dossier_id, items)
            self.db.update_dossier(
                dossier_id,
                status="verifying",
                proposal={
                    **(self.db.dossier(dossier_id).proposal or {}),  # type: ignore[union-attr]
                    "description": description,
                    "sender_notes": [{"sender": s, "note": n} for s, n in sorted(notes.items())],
                },
                verification={"question_fingerprint": self.runner.fingerprints.get(question)},
            )
        self.events.verifying.append(label.id)
        log.info(
            "Dossier Claude n°%d (%s) : proposition conforme, vérification par Jev de %d mail(s)"
            " corrigé(s) et %d autre(s).",
            dossier_id,
            label.id,
            len({m for m, _, c in items if c}),
            sum(1 for _, _, c in items if not c),
        )

    def verify(self) -> None:
        for dossier in self.db.dossiers():
            if dossier.status != "verifying":
                continue
            label = self.config.by_id.get(dossier.label_id)
            if label is None:
                continue
            question = self._questions(label)
            expected = (dossier.verification or {}).get("question_fingerprint")
            if expected != self.runner.fingerprints.get(question):
                # La version en place a changé pendant la vérification : on recommence.
                log.info(
                    "Dossier Claude n°%d : version en place changée, vérification reprise.",
                    dossier.id,
                )
                proposal = dossier.proposal or {}
                self._start_verification(
                    dossier.id,
                    label,
                    list(proposal.get("senders", [])),
                    proposal.get("description"),
                    {n["sender"]: n["note"] for n in proposal.get("sender_notes", [])},
                )
                self.events.verifying.remove(label.id)
                continue
            if not self._progress(dossier, label):
                return  # plafond de Jev atteint : la suite au prochain passage
            self._decide(self.db.dossier(dossier.id), label)  # type: ignore[arg-type]

    def _progress(self, dossier: Dossier, label: Label) -> bool:
        """Fait noter les mails en attente, dans la limite des plafonds de Jev. Renvoie True
        quand la vérification est complète."""
        proposal = dossier.proposal or {}
        notes = {n["sender"]: n["note"] for n in proposal.get("sender_notes", [])}
        new_config, new_learned = self._versions(
            label, proposal.get("description"), notes, proposal.get("senders", [])
        )
        old_config, old_learned = self.config, self.runner.learned
        senders = self.db.senders()
        pending: dict[str, list[str]] = {}
        for item in self.db.verification_items(dossier.id):
            if item.probabilities is None:
                pending.setdefault(item.message_id, []).append(item.version)
        for message_id, versions in pending.items():
            if not self.runner.can_ask_jev():
                return False
            state = self._state(message_id)
            if state is None:
                with self.db.transaction():
                    self.db.save_verification(dossier.id, message_id, "old", None)
                continue
            sender = senders.get(message_id)
            results = {}
            try:
                for version in sorted(versions, reverse=True):  # old puis new, même passage
                    config, learned = (
                        (old_config, old_learned) if version == "old" else (new_config, new_learned)
                    )
                    results[version] = self._ask(config, learned.notes_for(sender), state, label)
            except JevError as exc:
                log.warning("Vérification du dossier n°%d : Jev en échec (%s).", dossier.id, exc)
                self.runner.note_jev_failure(exc)
                return False
            with self.db.transaction():
                for version, (probabilities, tokens) in results.items():
                    self.db.save_verification(dossier.id, message_id, version, probabilities)
                    self.runner._spend(tokens, "background")
            self.runner.count_jev_mail()
            self.events.jev_mails += 1
        return True

    def _ask(
        self, config: Config, notes: Mapping[str, str], state: Mapping[str, Any], label: Label
    ) -> tuple[dict[str, dict[str, float]], int]:
        client = self.runner.client
        question = self._questions(label)
        first = ask(client, config, state, [question], notes)
        probabilities = dict(first.probabilities)
        tokens = first.input_tokens
        if label.family == "type":
            request = secondary_request(config, probabilities[TYPE_QUESTION])
            if request is not None:
                second = ask_secondary(client, config, state, request, notes)
                probabilities.update(second.probabilities)
                tokens += second.input_tokens
        return probabilities, tokens

    # ------------------------------------------------------------ à blanc

    def rehearse(
        self,
        label_id: str,
        *,
        force: bool = False,
        verify: bool = True,
        max_mails: int | None = None,
        on_mail: Callable[[], None] | None = None,
        on_plan: Callable[[int], None] | None = None,
    ) -> Rehearsal:
        """Joue un dossier sans rien enregistrer : appel réel à Claude, contrôles, puis
        vérification par Jev en mémoire. Avec `force`, le dossier part même si aucun ne
        s'ouvrirait (expéditeurs incohérents du label, sinon ses mails corrigés seuls)."""
        label = self.config.by_id[label_id]
        knowledge = self._knowledge()
        opening = next((o for o in detect(knowledge, self.config) if o.label_id == label_id), None)
        if opening is None:
            if not force:
                raise ValueError(
                    f"aucun dossier ne s'ouvrirait pour {label_id} (moins de "
                    f"{self.config.claude.min_senders} expéditeurs incohérents) ; --force pour "
                    "l'envoyer quand même"
                )
            entries = tuple(knowledge.incoherent_entries(label_id))
            opening = Opening(
                label_id,
                "label",
                None,
                entries,
                corrections_fingerprint(self._label_points(label_id)),
            )
        prepared = self.prepare(label, opening)
        result = Rehearsal(
            label_id, opening.kind, prepared.senders, len(prepared.emails), prepared.user
        )
        if not prepared.emails:
            raise ValueError(f"aucun mail corrigé avec son texte pour {label_id}")
        result.answer = self.claude.propose(prepared.system, prepared.user)  # type: ignore[union-attr]
        result.examined = self.examine(label, prepared, result.answer.proposal)
        if result.examined.status is not None or not verify:
            return result
        description, notes = result.examined.description, result.examined.notes
        plan = self.verification_plan(label, prepared.senders, description, notes)
        new_config, new_learned = self._versions(label, description, notes, prepared.senders)
        old_config, old_learned = self.config, self.runner.learned
        senders = self.db.senders()
        by_mail: dict[str, list[tuple[str, bool]]] = {}
        for message_id, version, corrected in plan:
            by_mail.setdefault(message_id, []).append((version, corrected))
        items: list[VerificationItem] = []
        if on_plan is not None:
            on_plan(len(by_mail) if max_mails is None else min(max_mails, len(by_mail)))
        for message_id, versions in by_mail.items():
            if max_mails is not None and result.jev_mails >= max_mails:
                result.complete = False
                break
            state = self._state(message_id)
            if state is None:
                continue
            sender = senders.get(message_id)
            result.headers[message_id] = (
                str(state.get("from") or ""),
                str(state.get("subject") or ""),
            )
            for version, corrected in sorted(versions, reverse=True):
                config, learned = (
                    (old_config, old_learned) if version == "old" else (new_config, new_learned)
                )
                probabilities, tokens = self._ask(config, learned.notes_for(sender), state, label)
                result.jev_tokens += tokens
                items.append(VerificationItem(message_id, version, corrected, probabilities))
            result.jev_mails += 1
            if on_mail is not None:
                on_mail()
        result.verdict = self.judge(label, items, old_config, new_config)
        result.refusal = result.verdict.refusal(self.config)
        return result

    # ------------------------------------------------------------ 4. décision

    def _decide(self, dossier: Dossier, label: Label) -> None:
        items = self.db.verification_items(dossier.id)
        proposal = dossier.proposal or {}
        notes = {n["sender"]: n["note"] for n in proposal.get("sender_notes", [])}
        new_config, _ = self._versions(
            label, proposal.get("description"), notes, proposal.get("senders", [])
        )
        verdict = self.judge(label, items, self.config, new_config)
        reason = verdict.refusal(self.config)
        now = self._now().isoformat(timespec="seconds")
        if reason is not None:
            with self.db.transaction():
                self.db.update_dossier(
                    dossier.id,
                    status="refused",
                    closed_at=now,
                    reason=reason,
                    verification={**(dossier.verification or {}), **verdict.as_dict()},
                )
                self.db.clear_verification(dossier.id)
            self.events.refused.append((label.id, reason))
            log.warning(
                "Dossier Claude n°%d (%s) refusé : %s. Chiffres : %s",
                dossier.id,
                label.id,
                reason,
                verdict.as_dict(),
            )
            return
        self._apply(dossier, label, items, proposal, verdict)

    def judge(
        self,
        label: Label,
        items: Iterable[VerificationItem],
        old_config: Config,
        new_config: Config,
    ) -> Verdict:
        """Compare l'ancienne version et la proposition, avec les règles par défaut (sans
        seuil appris ni étape 1 des types)."""
        wanted: dict[str, dict[str, bool]] = {}
        concerned = {t.id for t in old_config.types} if label.family == "type" else {label.id}
        for point in sorted(self._knowledge().usable, key=lambda p: p.corrected_at):
            if point.label_id in concerned:
                wanted.setdefault(point.message_id, {})[point.label_id] = point.accepted
        by_mail: dict[str, dict[str, VerificationItem]] = {}
        for item in items:
            by_mail.setdefault(item.message_id, {})[item.version] = item
        verdict = Verdict()
        for message_id, versions in sorted(by_mail.items()):
            new = versions.get("new")
            if new is None or new.probabilities is None:
                continue
            if new.corrected:
                old = versions.get("old")
                if old is None or old.probabilities is None or message_id not in wanted:
                    continue
                verdict.corrected += 1
                right_old = self._right(old_config, wanted[message_id], old.probabilities)
                right_new = self._right(new_config, wanted[message_id], new.probabilities)
                verdict.right_old += right_old
                verdict.right_new += right_new
                if right_old and not right_new:
                    verdict.became_wrong.append(message_id)
            else:
                current = self.db.answers(message_id)
                stored = {q: a.probabilities for q, a in current.items()}
                verdict.uncorrected += 1
                before = family_signature(old_config, label, stored)
                after = family_signature(new_config, label, new.probabilities)
                if before is not None and before != after:
                    verdict.changed += 1
                    verdict.changed_mails.append(
                        (message_id, describe_change(label, before, after))
                    )
        return verdict

    def _right(
        self,
        config: Config,
        wanted: Mapping[str, bool],
        probabilities: Mapping[str, Mapping[str, float]],
    ) -> bool:
        for label_id, accepted in wanted.items():
            label = config.by_id.get(label_id)
            if label is None:
                continue
            if is_posted(config, label, probabilities) != accepted:
                return False
        return True

    def _apply(
        self,
        dossier: Dossier,
        label: Label,
        items: list[VerificationItem],
        proposal: Mapping[str, Any],
        verdict: Verdict,
    ) -> None:
        """Adoption : nouvelle version en base, notes de la vérification définitives, puis
        seuils recalculés et labels réappliqués (par le passage)."""
        learned = self.runner.learned
        notes = {n["sender"]: n["note"] for n in proposal.get("sender_notes", [])}
        senders = set(proposal.get("senders", []))
        label_notes = {s: n for s, n in learned.notes.get(label.id, {}).items() if s not in senders}
        label_notes.update(notes)
        description = proposal.get("description") or learned.descriptions.get(label.id)
        base_label = self.runner.base_config.by_id[label.id]
        now = self._now().isoformat(timespec="seconds")
        with self.db.transaction():
            version_id = self.db.add_version(
                label.id,
                description=description,
                sender_notes=label_notes,
                base_fingerprint=base_fingerprint(base_label),
                origin="claude",
                dossier_id=dossier.id,
            )
            self.db.update_dossier(
                dossier.id,
                status="applied",
                closed_at=now,
                verification={**(dossier.verification or {}), **verdict.as_dict()},
            )
        self.runner.reload_learned()
        fingerprints: QuestionFingerprints = self.runner.fingerprints
        senders_by_mail = self.db.senders()
        with self.db.transaction():
            for item in items:
                if item.version != "new" or item.probabilities is None:
                    continue
                expected = fingerprints.for_sender(senders_by_mail.get(item.message_id))
                for question, probabilities in item.probabilities.items():
                    key = TYPE_QUESTION if question == SECONDARY_TYPE_QUESTION else question
                    self.db.save_answer(item.message_id, question, expected[key], probabilities)
            self.db.clear_verification(dossier.id)
        self.events.applied.append(label.id)
        log.info(
            "Dossier Claude n°%d (%s) appliqué (version %d) : %s. Chiffres : %s",
            dossier.id,
            label.id,
            version_id,
            "nouvelle description" if proposal.get("description") else "notes seulement",
            verdict.as_dict(),
        )
