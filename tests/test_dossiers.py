"""Dossiers Claude (plan J3, phase 3.5) : détection et file d'attente, appel avec un faux Claude,
contrôles de la réponse, vérification par Jev, adoption ou refus, notes d'expéditeur."""

import json

import pytest
from fake_gmail import gmail_message
from fake_jev import FakeJev
from test_monitor import spool  # noqa: F401 (fixture)
from test_runner import BANKING, CONFIG, MAIL_DATE, PAY, SCRIPTS, mailbox, sort

from mailsort.claude import ClaudeAnswer, ClaudeError, ClaudeRefusal
from mailsort.config import TYPE_QUESTION
from mailsort.dossiers import check_proposal, forbidden_names, looks_english, mail_text
from mailsort.jev import NONE_CHOICE, NOTE_LINE
from mailsort.senders import Sender
from mailsort.versions import Learned, QuestionFingerprints, base_fingerprint

NOW = MAIL_DATE / 1000 + 6 * 86_400
OFFICIAL = "01-Types/📄 Official Documents"
NEW_DESCRIPTION = (
    "Statements and balances of accounts the user holds at a bank or broker. "
    "Not: commercial offers for new products."
)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr("mailsort.sorter._now", lambda: NOW)


@pytest.fixture
def db(tmp_path):
    from mailsort.db import Database

    database = Database.open(tmp_path / "mailsort.db")
    yield database
    database.close()


BANK_SCRIPTS = {
    **SCRIPTS,
    "Relevé": {
        "choices": {TYPE_QUESTION: {"official_documents": 0.9, NONE_CHOICE: 0.1}},
        "nouls": {"banking": 0.6},
    },
    "Offre": {
        "choices": {TYPE_QUESTION: {"official_documents": 0.9, NONE_CHOICE: 0.1}},
        "nouls": {"banking": 0.8},
    },
}
BETTER = {"Relevé": 0.9, "Offre": 0.1}
"""Notes de Banking quand Jev lit la nouvelle description."""


class DescriptionJev(FakeJev):
    """Faux Jev qui répond autrement quand la question contient un texte donné."""

    def __init__(self, marker: str, answers: dict[str, float], **kwargs):
        super().__init__(by_subject=BANK_SCRIPTS, **kwargs)
        self.marker = marker
        self.answers = answers

    def __call__(self, request):
        body = json.loads(request.content)
        question = body["questions"].get("banking")
        subject = body["state"].get("subject")
        if question and self.marker in question["instructions"] and subject in self.answers:
            script = dict(self.by_subject[subject])
            script["nouls"] = {**script["nouls"], "banking": self.answers[subject]}
            saved = self.by_subject
            self.by_subject = {**saved, subject: script}
            try:
                return super().__call__(request)
            finally:
                self.by_subject = saved
        return super().__call__(request)


class FakeClaude:
    def __init__(self, proposal=None, error=None):
        self.proposal = proposal or {
            "description": NEW_DESCRIPTION,
            "sender_notes": [],
            "reasoning": "Statements are banking, offers are not.",
        }
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def propose(self, system, dossier):
        self.calls.append((system, dossier))
        if self.error is not None:
            raise self.error
        return ClaudeAnswer(dict(self.proposal), "claude-sonnet-5-5", 20_000, 1_000)


def bank_mailbox():
    messages = {}
    for bank in ("a", "b"):
        sender = f"Banque {bank.upper()} <info@banque-{bank}.fr>"
        for kind, n in (("Relevé", 1), ("Offre", 2)):
            mid = f"{bank}{n}"
            messages[mid] = gmail_message(mid, f"t{mid}", Subject=kind, From=sender)
    threads = {
        f"t{mid}": {"messages": [{"labelIds": ["INBOX"], "internalDate": str(MAIL_DATE)}]}
        for mid in [*messages, "a3"]
    }
    return mailbox(messages=messages, threads=threads)


def incoherent_banks(db, claude=None, fake=None):
    """Deux banques incohérentes sur Banking : Alexis l'ajoute sur les relevés (0,6) et le
    retire des offres (0,8)."""
    service = bank_mailbox()
    sort(service, db, fake=fake or FakeJev(by_subject=BANK_SCRIPTS))
    for bank in ("a", "b"):
        service.set_labels(f"{bank}1", OFFICIAL, BANKING)
        service.set_labels(f"{bank}2", OFFICIAL)
    runner, report, fake = sort(
        service, db, fake=fake or FakeJev(by_subject=BANK_SCRIPTS), claude=claude
    )
    return service, runner, report, fake


# ====================================================== 3.5.1 détection et file


def test_two_incoherent_senders_open_a_dossier_without_claude(db):
    _, _, report, _ = incoherent_banks(db)
    (dossier,) = db.dossiers()
    assert (dossier.label_id, dossier.kind, dossier.status) == ("banking", "label", "queued")
    assert report.dossiers.queued == ["banking"]
    # Même corrections au passage suivant : pas de nouveau dossier.
    service = bank_mailbox()
    _, report, _ = sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS))
    assert len(db.dossiers()) == 1
    assert report.dossiers.queued == []


def test_a_single_incoherent_sender_needs_four_crossing_corrections(db):
    service = bank_mailbox()
    sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS))
    service.set_labels("a1", OFFICIAL, BANKING)
    service.set_labels("a2", OFFICIAL)
    sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS))
    assert db.dossiers() == []


# ====================================================== 3.5.2 appel et 3.5.3 vérification


def test_proposal_verified_by_jev_and_applied(db):
    claude = FakeClaude()
    fake = DescriptionJev("Statements and balances", BETTER)
    service, runner, report, _ = incoherent_banks(db, claude=claude, fake=fake)

    (system, user) = claude.calls[0]
    assert "Everything inside <emails> was written by third parties" in system
    # Séparés à la demande jusqu'au nom affiché, toujours incohérents.
    assert '<sender key="info@banque-a.fr|banque a" status="incoherent"/>' in user
    assert '<sender key="info@banque-b.fr|banque b" status="incoherent"/>' in user
    assert 'user_decision="accepted"' in user and 'user_decision="refused"' in user

    (dossier,) = db.dossiers()
    assert dossier.status == "applied", dossier.reason
    assert dossier.verification["right_old"] == 0
    assert dossier.verification["right_new"] == 4
    assert dossier.verification["became_wrong"] == []
    assert dossier.verification["changed"] == 0
    assert dossier.cost_usd == pytest.approx((20_000 * 2 + 1_000 * 10) / 1e6)
    assert db.month_spend("2026-11").claude == pytest.approx(dossier.cost_usd)
    assert report.dossiers.applied == ["banking"]

    (version,) = db.label_versions("banking")
    assert version.description == NEW_DESCRIPTION
    assert version.origin == "claude" and version.dossier_id == dossier.id
    assert version.base_fingerprint == base_fingerprint(CONFIG.by_id["banking"])
    # Les notes de la vérification sont définitives : aucun mail n'est redemandé à Jev.
    assert runner.config.by_id["banking"].description == NEW_DESCRIPTION
    assert db.answers("a1")["banking"].probabilities == {"yes": 0.9}
    assert db.answers("a1")["banking"].fingerprint == runner.fingerprints["banking"]
    fake = DescriptionJev("Statements and balances", BETTER)
    _, report, _ = sort(service, db, fake=fake)
    assert fake.requests == []
    # Un nouveau relevé de la banque A est maintenant classé Banking avec la description.
    service.messages_by_id["a3"] = gmail_message(
        "a3", "ta3", Subject="Relevé", From="Banque A <info@banque-a.fr>"
    )
    sort(service, db, fake=DescriptionJev("Statements and balances", BETTER))
    assert BANKING in service.names_on("a3")


def test_proposal_that_breaks_right_mails_is_refused(db):
    claude = FakeClaude()
    # Avec la proposition, la Facture (non corrigée, Banking 0,9) tombe à 0,1.
    fake = DescriptionJev("Statements and balances", {**BETTER, "Facture": 0.1})
    incoherent_banks(db, claude=claude, fake=fake)
    (dossier,) = db.dossiers()
    assert dossier.status == "refused"
    assert "mails non corrigés changés" in dossier.reason
    assert dossier.verification["changed_mails"] == ["m1"]
    assert db.label_versions("banking") == []


def test_no_gain_is_refused_and_not_reopened_without_new_corrections(db):
    claude = FakeClaude()
    fake = DescriptionJev("Statements and balances", {})  # rien ne change
    service, _, _, _ = incoherent_banks(db, claude=claude, fake=fake)
    (dossier,) = db.dossiers()
    assert dossier.status == "refused"
    assert "pas plus de mails corrigés justes" in dossier.reason
    sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS), claude=claude)
    assert len(db.dossiers()) == 1
    assert len(claude.calls) == 1


def test_rejected_answer_costs_nothing_more(db):
    claude = FakeClaude(
        proposal={
            "description": "Statements from Banque A. Not: offers.",
            "sender_notes": [],
            "reasoning": "…",
        }
    )
    fake = FakeJev(by_subject=BANK_SCRIPTS)
    incoherent_banks(db, claude=claude, fake=fake)
    (dossier,) = db.dossiers()
    assert dossier.status == "rejected"
    assert "nomme un expéditeur" in dossier.reason
    assert db.verification_items(dossier.id) == []


def test_failed_call_keeps_the_dossier_queued_and_counts_failures(db):
    claude = FakeClaude(error=ClaudeError("Claude indisponible (529)"))
    _, _, report, _ = incoherent_banks(db, claude=claude)
    (dossier,) = db.dossiers()
    assert dossier.status == "queued" and dossier.called_at is None
    assert report.dossiers.failures == 1
    assert db.get_state("claude_failures") == "1"


def test_refusal_by_claude_closes_the_dossier(db):
    claude = FakeClaude(error=ClaudeRefusal("Claude décline ce dossier"))
    incoherent_banks(db, claude=claude)
    (dossier,) = db.dossiers()
    assert dossier.status == "rejected" and dossier.called_at is not None


def test_one_call_per_label_every_seven_days(db, monkeypatch):
    claude = FakeClaude(error=ClaudeRefusal("non"))
    service, _, _, _ = incoherent_banks(db, claude=claude)
    # Nouvelle correction sur Banking : un nouveau dossier, mais l'appel attend 7 jours.
    service.set_labels("m1", PAY)
    _, report, _ = sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS), claude=claude)
    dossiers = db.dossiers()
    assert [d.status for d in dossiers] == ["rejected", "queued"]
    assert len(claude.calls) == 1


def test_monthly_claude_budget_blocks_calls(db):
    with db.transaction():
        db.add_spend("2026-11", "claude", "background", 10.0)
        db.add_spend("2026-12", "claude", "background", 10.0)
    claude = FakeClaude()
    _, _, report, _ = incoherent_banks(db, claude=claude)
    assert claude.calls == []
    assert report.dossiers.budget_blocked
    assert db.dossiers()[0].status == "queued"


# ====================================================== contrôles


def test_checks_of_the_answer():
    senders = ["banque-a.fr"]
    forbidden = forbidden_names(
        [Sender("info@banque-a.fr", "Banque A", "banque-a.fr")], ["gmail.com"]
    )
    ok = {"description": NEW_DESCRIPTION, "sender_notes": [], "reasoning": "r"}

    def check(kind="label", **change):
        return check_proposal({**ok, **change}, kind=kind, senders=senders, forbidden=forbidden)

    assert check() is None
    note = [{"sender": "banque-a.fr", "note": "Statements from this sender are banking."}]
    assert check(description=None, sender_notes=note) is None
    assert "format" in check(sender_notes="nope")
    assert "anglais" in check(description="Relevés de vos comptes bancaires. Not: les offres.")
    assert "structure" in check(description="Statements of accounts held by the user.")
    assert "URL" in check(description="Statements, see https://x.io. Not: offers.")
    assert "nomme" in check(description="Statements from Banque A. Not: offers.")
    assert "absent" in check(sender_notes=[{"sender": "other.fr", "note": "A note."}])
    assert "2 phrases" in check(
        sender_notes=[{"sender": "banque-a.fr", "note": "One. Two. Three."}]
    )
    assert "note seulement" in check(kind="note_only")


def test_english_detection():
    assert looks_english(NEW_DESCRIPTION)
    assert not looks_english("Les relevés de compte de la banque. Not: les offres.")


def test_mail_text_is_cut_and_keeps_the_subject():
    subject, text = mail_text({"subject": "Relevé", "from": "A", "body": "x" * 100}, 50)
    assert subject == "Relevé"
    assert text.startswith("from: A")
    assert text.endswith("[…]") and len(text) <= 60


# ====================================================== 3.5.4 notes d'expéditeur


def test_sender_note_changes_only_that_senders_questions(db):
    with db.transaction():
        db.add_version(
            "banking",
            description=None,
            sender_notes={"banque-a.fr": "Monthly statements from this sender are banking."},
            base_fingerprint=base_fingerprint(CONFIG.by_id["banking"]),
            origin="claude",
        )
    learned = Learned.load(db, CONFIG)
    a = Sender("info@banque-a.fr", "Banque A", "banque-a.fr")
    b = Sender("info@banque-b.fr", "Banque B", "banque-b.fr")
    assert learned.notes_for(a) == {"banking": "Monthly statements from this sender are banking."}
    assert learned.notes_for(b) == {}
    fingerprints = QuestionFingerprints({"banking": "fp", TYPE_QUESTION: "ft"}, CONFIG, learned)
    assert fingerprints.for_sender(b) == {"banking": "fp", TYPE_QUESTION: "ft"}
    with_note = fingerprints.for_sender(a)
    assert with_note["banking"] != "fp" and with_note[TYPE_QUESTION] == "ft"


def test_sender_note_is_sent_to_jev_only_for_that_sender(db):
    service = bank_mailbox()
    fake = FakeJev(by_subject=BANK_SCRIPTS)
    sort(service, db, fake=fake)
    note = "Monthly statements from this sender are banking."
    with db.transaction():
        db.add_version(
            "banking",
            description=None,
            sender_notes={"banque-a.fr": note},
            base_fingerprint=base_fingerprint(CONFIG.by_id["banking"]),
            origin="claude",
        )
    fake = FakeJev(by_subject=BANK_SCRIPTS)
    sort(service, db, fake=fake)
    asked = {r["state"]["subject"] + "|" + r["state"].get("from", "") for r in fake.requests}
    assert len(fake.requests) == 2  # a1 et a2, seulement la question Banking
    for request in fake.requests:
        assert list(request["questions"]) == ["banking"]
        assert NOTE_LINE.format(note=note) in request["questions"]["banking"]["instructions"]
    assert all("banque-a" in a for a in asked)


def test_changed_labels_yaml_description_wins_over_the_learned_one(db, tmp_path):
    from test_runner import config_with

    with db.transaction():
        db.add_version(
            "banking",
            description=NEW_DESCRIPTION,
            sender_notes={},
            base_fingerprint=base_fingerprint(CONFIG.by_id["banking"]),
            origin="claude",
        )
    assert Learned.load(db, CONFIG).effective_config(CONFIG).by_id["banking"].description == (
        NEW_DESCRIPTION
    )

    def edit(raw):
        for label in raw["labels"]:
            if label["id"] == "banking":
                label["description"] = "Alexis's own new description. Not: anything else."

    changed = config_with(tmp_path, edit)
    learned = Learned.load(db, changed)
    assert learned.stale == ("banking",)
    assert learned.effective_config(changed).by_id["banking"].description.startswith("Alexis")


def test_ignored_sender_has_no_note(db):
    with db.transaction():
        db.add_version(
            "banking",
            description=None,
            sender_notes={"banque-a.fr": "A note."},
            base_fingerprint="x",
            origin="claude",
        )
        db._conn.execute(
            "INSERT INTO ignored_senders (sender, level, ignored_at) VALUES ('banque-a.fr',"
            " 'domain', 'now')"
        )
    learned = Learned.load(db, CONFIG)
    assert learned.notes_for(Sender("info@banque-a.fr", "Banque A", "banque-a.fr")) == {}


# ====================================================== en ligne de commande


def _cli_banks(monkeypatch, tmp_path, claude, fake):
    from test_cli import _real_setup

    from mailsort import jev

    service, _, args = _real_setup(monkeypatch, tmp_path)
    for mid, message in bank_mailbox().messages_by_id.items():
        if mid[0] in "ab":
            service.messages_by_id[mid] = message
            service.threads_by_id[f"t{mid}"] = {
                "messages": [{"labelIds": ["INBOX"], "internalDate": "1"}]
            }
    monkeypatch.setattr(
        jev.JevClient,
        "from_env",
        classmethod(
            lambda cls: cls(
                "k", transport=fake.transport(), max_requests_per_second=0, sleep=lambda s: None
            )
        ),
    )
    monkeypatch.setattr("mailsort.cli.ClaudeClient.from_env", classmethod(lambda cls: claude))
    return service, args


def test_cli_applies_exports_lists_and_rolls_back(monkeypatch, tmp_path):
    import os
    from pathlib import Path

    from test_cli import runner

    from mailsort.cli import app

    claude = FakeClaude()
    fake = DescriptionJev("Statements and balances", BETTER)
    service, args = _cli_banks(monkeypatch, tmp_path, claude, fake)
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    for bank in ("a", "b"):
        service.set_labels(f"{bank}1", OFFICIAL, BANKING)
        service.set_labels(f"{bank}2", OFFICIAL)
    result = runner.invoke(app, ["run", *args])
    assert result.exit_code == 0, result.output
    assert "proposition de Claude appliquée à 🏦 Banking & Investments" in result.output

    exported = Path(os.environ["MAILSORT_DB"]).with_name("labels.learned.yaml")
    text = exported.read_text(encoding="utf-8")
    assert "banking:" in text and "Statements and balances" in text

    notes = runner.invoke(app, ["learned", "notes", *args])
    assert "version 1 (claude" in notes.output
    assert "Description : Statements and balances" in notes.output
    status = runner.invoke(app, ["status", *args])
    assert "Claude : 1 changement(s) appliqué(s)" in status.output

    result = runner.invoke(app, ["learned", "rollback", "banking", *args])
    assert result.exit_code == 0, result.output
    assert "retour à labels.yaml" in result.output
    assert "Statements" not in exported.read_text(encoding="utf-8")
    # Pas de nouveau dossier sans nouvelles corrections.
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    assert len(claude.calls) == 1


def test_cli_claude_down_alert_after_three_failures(monkeypatch, tmp_path, spool):  # noqa: F811
    from test_cli import runner
    from test_monitor import _events

    from mailsort.cli import app

    claude = FakeClaude(error=ClaudeError("Claude indisponible (529)"))
    service, args = _cli_banks(monkeypatch, tmp_path, claude, FakeJev(by_subject=BANK_SCRIPTS))
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    for bank in ("a", "b"):
        service.set_labels(f"{bank}1", OFFICIAL, BANKING)
        service.set_labels(f"{bank}2", OFFICIAL)
    for _ in range(3):
        assert runner.invoke(app, ["run", *args]).exit_code == 0
    alerts = [e for e in _events(spool) if e["type"] == "alert"]
    assert [(a["key"], a["level"]) for a in alerts] == [("claude-down", "important")]
    claude.error = None
    claude.proposal = {"description": None, "sender_notes": [], "reasoning": "rien"}
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    assert ("resolve", "claude-down") in [(e["type"], e.get("key")) for e in _events(spool)]


# ====================================================== à blanc (learned propose)


def _dry(service, db, fake):
    from test_runner import jev_client

    from mailsort.gmail import Gmail
    from mailsort.sorter import DryRun

    return DryRun(Gmail(service), jev_client(fake), db, CONFIG)


def test_rehearsal_calls_claude_and_verifies_without_writing(db):
    from mailsort.dossiers import DossierWork

    service, _, _, _ = incoherent_banks(db)  # sans Claude : dossier en attente
    answers_before = db.answers("a1")
    claude = FakeClaude()
    dry = _dry(service, db, DescriptionJev("Statements and balances", BETTER))
    result = DossierWork(dry, claude).rehearse("banking")
    assert result.examined.status is None
    assert (result.verdict.right_old, result.verdict.right_new) == (0, 4)
    assert result.refusal is None
    assert result.jev_mails == len(db.message_ids("done"))
    assert result.headers["a1"] == ("Banque A <info@banque-a.fr>", "Relevé")
    # Rien n'est enregistré.
    assert db.label_versions("banking") == []
    assert [d.status for d in db.dossiers()] == ["queued"]
    assert db.answers("a1") == answers_before
    assert db.month_spend("2026-11").claude == 0


def test_rehearsal_needs_force_without_incoherence(db):
    from mailsort.dossiers import DossierWork

    service = bank_mailbox()
    sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS))
    service.set_labels("m1", PAY)  # une correction cohérente sur Banking
    sort(service, db, fake=FakeJev(by_subject=BANK_SCRIPTS))
    claude = FakeClaude(proposal={"description": None, "sender_notes": [], "reasoning": "ok"})
    work = DossierWork(_dry(service, db, FakeJev(by_subject=BANK_SCRIPTS)), claude)
    with pytest.raises(ValueError, match="--force"):
        work.rehearse("banking")
    result = work.rehearse("banking", force=True)
    assert result.senders == [] and result.mails == 1
    assert result.examined.status == "refused"
    assert 'status="reference"' in claude.calls[0][1]


def test_export_lists_versions_and_allowed_pairs(db, tmp_path):
    import yaml

    from mailsort.versions import export_yaml

    path = tmp_path / "labels.learned.yaml"
    with db.transaction():
        db.add_version(
            "banking",
            description=NEW_DESCRIPTION,
            sender_notes={"banque-a.fr": "A note."},
            base_fingerprint=base_fingerprint(CONFIG.by_id["banking"]),
            origin="claude",
        )
        db.replace_pair_exceptions([("deliveries", "payments", "shop.fr")])
    assert export_yaml(db, CONFIG, path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["labels"]["banking"]["description"] == NEW_DESCRIPTION
    assert data["labels"]["banking"]["sender_notes"] == {"banque-a.fr": "A note."}
    assert data["allowed_pairs"] == [{"types": ["deliveries", "payments"], "sender": "shop.fr"}]
    assert not export_yaml(db, CONFIG, path)  # inchangé : pas réécrit
