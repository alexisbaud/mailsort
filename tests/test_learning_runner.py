"""Corrections v2 et apprentissage dans un vrai passage (plan J3, phases 3.2 et 3.3) : ce qui
compte, corbeille et 🗑️ Deletable, quarantaine, 🤔 To Review, place prise par les corrections,
seuils appris appliqués dans le même passage."""

import pytest
from fake_gmail import gmail_message
from test_runner import (
    BANKING,
    CONFIG,
    MAIL_DATE,
    MARKETING,
    PAY,
    REVIEW,
    SCRIPTS,
    config_with,
    mailbox,
    sort,
)

from mailsort.config import TYPE_QUESTION
from mailsort.engine import NONE_OPTION
from mailsort.jev import NONE_CHOICE

NOW = MAIL_DATE / 1000 + 6 * 86_400
"""« Maintenant » dans ces tests : six jours après la date des mails de test."""


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr("mailsort.sorter._now", lambda: NOW)


@pytest.fixture
def db(tmp_path):
    from mailsort.db import Database

    database = Database.open(tmp_path / "mailsort.db")
    yield database
    database.close()


def trash(service, message_id):
    service.messages_by_id[message_id]["labelIds"].append("TRASH")


def untrash(service, message_id):
    service.messages_by_id[message_id]["labelIds"].remove("TRASH")


def active(db, label_id=None):
    rows = [r for r in db.learning_rows() if label_id is None or r.label_id == label_id]
    return [(r.message_id, r.label_id, r.action, r.source) for r in rows if not r.quarantined]


# ====================================================== 3.2.1 — ce qui compte


def test_label_added_before_first_processing_is_kept_but_not_learned(db):
    service = mailbox()
    sort(service, db)
    service.messages_by_id["m5"] = gmail_message("m5", "t5", Subject="Rien")
    service.set_labels("m5", MARKETING)  # posé avant le premier traitement de m5
    sort(service, db)
    assert db.locks("m5") == {"marketing": True}
    assert MARKETING in service.names_on("m5")
    assert active(db) == []
    assert db.learned_thresholds() == []


def test_trash_before_first_processing_is_ignored(db):
    service = mailbox()
    sort(service, db)
    service.messages_by_id["m5"] = gmail_message("m5", "t5", Subject="Promo")
    trash(service, "m5")  # jamais vu par le programme
    _, report, _ = sort(service, db)
    assert report.deletions == 0
    assert report.deletions_ignored == {"not_processed": 1}


def test_disappearance_is_never_a_refusal_and_corrections_survive(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)  # retire Banking
    sort(service, db)
    del service.messages_by_id["m1"]  # supprimé pour de bon
    _, report, _ = sort(service, db)
    assert report.corrections == []
    assert active(db) == [("m1", "banking", "removed", "gmail")]
    assert report.vanished == 1
    _, report, _ = sort(service, db)
    assert report.vanished == 0  # noté une seule fois


# ================================================= 3.2.2 — corbeille et Deletable


def test_trash_counts_as_deletable_acceptance_with_jev_note(db):
    service = mailbox()
    sort(service, db)
    trash(service, "m4")  # « Rien » : Deletable noté 0
    _, report, _ = sort(service, db)
    assert report.deletions == 1
    (row,) = [r for r in db.learning_rows() if r.source == "trash"]
    assert (row.message_id, row.label_id, row.action) == ("m4", "deletable", "added")
    assert row.current_probability == 0.0
    assert row.has_text
    assert row.types_profile[TYPE_QUESTION][NONE_OPTION] == 1.0
    # Ne touche qu'au seuil de Deletable.
    assert {r["label_id"] for r in db.learned_thresholds()} == {"deletable"}


def test_restoration_cancels_the_trash_correction(db):
    service = mailbox()
    sort(service, db)
    trash(service, "m4")
    sort(service, db)
    untrash(service, "m4")
    _, report, _ = sort(service, db)
    assert report.restored == 1
    assert active(db) == []
    assert db.learned_thresholds() == []


def test_emptied_trash_keeps_the_correction(db):
    service = mailbox()
    sort(service, db)
    trash(service, "m4")
    sort(service, db)
    del service.messages_by_id["m4"]  # corbeille vidée
    _, report, _ = sort(service, db)
    assert report.restored == 0
    assert active(db) == [("m4", "deletable", "added", "trash")]


def test_old_mail_protected_mail_and_spam_are_ignored(db, monkeypatch):
    service = mailbox()
    sort(service, db)
    trash(service, "m1")  # Payments protège de Deletable
    service.messages_by_id["m2"]["labelIds"].append("SPAM")  # spam : ni suppression, ni rien
    _, report, _ = sort(service, db)
    assert report.deletions == 0
    assert report.deletions_ignored == {"protected": 1}
    assert active(db) == []

    monkeypatch.setattr("mailsort.sorter._now", lambda: MAIL_DATE / 1000 + 91 * 86_400)
    trash(service, "m4")
    _, report, _ = sort(service, db)
    assert report.deletions_ignored == {"old": 1}


def test_big_cleanup_ignores_deletions_beyond_the_cap(db, tmp_path):
    config = config_with(
        tmp_path, lambda raw: raw.setdefault("learning", {}).update(deletions_per_pass=1)
    )
    service = mailbox()
    sort(service, db, config=config)
    trash(service, "m2")
    trash(service, "m4")
    _, report, _ = sort(service, db, config=config)
    assert report.deletions == 1
    assert report.deletions_ignored == {"cap": 1}


def test_trash_on_to_review_mail_counts_for_deletable(db):
    service = mailbox()
    sort(service, db)
    assert REVIEW in service.names_on("m4")
    trash(service, "m4")
    _, report, _ = sort(service, db)
    assert report.deletions == 1


# ================================================= 3.2.3 — quarantaine


def test_mass_corrections_are_quarantined_then_released(db, tmp_path):
    from typer.testing import CliRunner

    config = config_with(
        tmp_path, lambda raw: raw.setdefault("learning", {}).update(mass_correction_threshold=1)
    )
    service = mailbox(messages={"m5": gmail_message("m5", "t5", Subject="Facture")})
    sort(service, db, config=config)
    service.set_labels("m1", PAY)  # Banking retiré sur deux mails d'un coup
    service.set_labels("m5", PAY)
    _, report, _ = sort(service, db, config=config)
    assert report.quarantined == {"banking": 2}
    assert db.quarantined_counts() == {"banking": 2}
    assert db.locks("m1") == {"banking": False}  # gardées et verrouillées
    assert db.learned_thresholds() == []  # sans effet sur l'apprentissage
    assert BANKING not in service.names_on("m1")

    with db.transaction():
        released = db.release_quarantine()
    assert released == {"banking": 2}
    sort(service, db, config=config)
    assert [r["label_id"] for r in db.learned_thresholds()] == ["banking"]
    del CliRunner


# ================================================= 3.2.4 — 🤔 To Review


def test_label_added_to_a_review_mail_is_accepted_and_review_removed(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m4", REVIEW, "03-Domains/💼 Work")
    _, report, _ = sort(service, db)
    assert ("m4", "work", "added") in report.corrections
    assert REVIEW not in service.names_on("m4")  # retiré par le programme
    assert not [c for c in report.corrections if c[1] == "to_review"]


def test_review_removed_with_a_label_in_the_same_gesture_is_not_seen(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m4", "03-Domains/💼 Work")  # ajoute Work et retire To Review
    _, report, _ = sort(service, db)
    assert [c[1] for c in report.corrections] == ["work"]


def test_review_put_by_hand_is_kept_and_teaches_nothing(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY, BANKING, REVIEW)
    sort(service, db)
    _, report, _ = sort(service, db)
    assert REVIEW in service.names_on("m1")
    assert db.learned_thresholds() == []


def test_seen_without_label_is_learned_for_similar_mails(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m4")  # « vu, aucun label »
    sort(service, db)
    assert REVIEW not in service.names_on("m4")
    assert db.locks("m4") == {"to_review": False}
    assert db.learned_thresholds() == []  # ce n'est un refus d'aucun label
    service.messages_by_id["m6"] = gmail_message("m6", "t6", Subject="Rien")
    sort(service, db)
    assert REVIEW not in service.names_on("m6")  # même domaine, profil identique


# ================================================= 3.2.5 — place au-delà de la limite


def test_space_limit_deletes_oldest_unused_corrections(db, tmp_path):
    other = gmail_message("m5", "t5", Subject="Facture", From="Autre <factures@autre.fr>")
    service = mailbox(messages={"m5": other})
    config = config_with(
        tmp_path, lambda raw: raw.setdefault("limits", {}).update(corrections_max_mb=0.000001)
    )
    sort(service, db)
    service.set_labels("m1", PAY)  # Banking retiré sur deux factures de deux expéditeurs
    sort(service, db)
    service.set_labels("m5", PAY)
    sort(service, db)
    assert len(active(db, "banking")) == 2
    _, report, _ = sort(service, db, config=config)
    # Les deux servent (chacune fixe le seuil de son expéditeur) : elles partent quand même,
    # de la plus ancienne à la plus récente, tant que la limite n'est pas atteinte.
    assert report.corrections_deleted == 2
    assert db.locks("m1") == {"banking": False}  # le verrou reste


# ====================================================== 3.3 — seuils appliqués


def test_learned_threshold_applies_to_other_mails_in_the_same_pass(db):
    """Facture notée Payments 0,45 : non posé. Alexis l'ajoute sur une ; au même passage,
    l'autre facture du même expéditeur reçoit Payments."""
    scripts = dict(SCRIPTS)
    scripts["Facture basse"] = {
        "choices": {TYPE_QUESTION: {"payments": 0.45, NONE_CHOICE: 0.55}},
        "nouls": {},
    }
    from fake_jev import FakeJev

    service = mailbox(
        messages={
            "m5": gmail_message("m5", "t5", Subject="Facture basse"),
            "m6": gmail_message("m6", "t6", Subject="Facture basse"),
        }
    )
    sort(service, db, fake=FakeJev(by_subject=scripts))
    assert PAY not in service.names_on("m5") | service.names_on("m6")
    service.set_labels("m5", PAY)
    _, report, _ = sort(service, db, fake=FakeJev(by_subject=scripts))
    assert PAY in service.names_on("m6")
    (change,) = report.learned_changes
    assert (change.label_id, change.sender, change.new) == ("payments", "example.com", 0.43)
    assert report.learned_mails["payments|example.com"] == 1
    rows = db.learned_thresholds()
    assert [(r["label_id"], r["threshold"]) for r in rows] == [("payments", 0.43)]
    # Passage suivant : rien ne change plus.
    _, report, _ = sort(service, db, fake=FakeJev(by_subject=scripts))
    assert report.learned_changes == [] and report.changed == 0


# ====================================================== eval : accord avec les corrections


def test_eval_agreement_with_corrections(db):
    from fake_jev import FakeJev

    from mailsort.evaluate import corrections_agreement

    scripts = dict(SCRIPTS)
    scripts["Facture basse"] = {
        "choices": {TYPE_QUESTION: {"payments": 0.45, NONE_CHOICE: 0.55}},
        "nouls": {},
    }
    service = mailbox(
        messages={
            f"m{i}": gmail_message(f"m{i}", f"t{i}", Subject="Facture basse") for i in (5, 6, 7)
        }
    )
    runner, _, _ = sort(service, db, fake=FakeJev(by_subject=scripts))
    service.set_labels("m5", PAY)
    service.set_labels("m6", PAY)
    runner, _, _ = sort(service, db, fake=FakeJev(by_subject=scripts))
    result = corrections_agreement(db, CONFIG, runner.fingerprints)
    assert (result.mails, result.corrections) == (2, 2)
    # Seuils par défaut : Payments jamais posé à 0,45. Appris (chaque mail mis de côté, l'autre
    # facture suffit) : posé sur les deux.
    assert (result.default_ok, result.learned_ok) == (0, 2)
    assert result.uncorrected_changed == ["m7"]
    assert result.changes == {"+payments": 1, "-to_review": 1}  # il a enfin un repère


def test_learned_thresholds_command(monkeypatch, tmp_path):
    from test_cli import _real_setup, runner

    from mailsort.cli import app

    service, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["learned", "thresholds", *config]).output.startswith("Aucune")
    runner.invoke(app, ["run", *config])
    assert runner.invoke(app, ["learned", "thresholds", *config]).output.startswith("Rien")
    service.set_labels("m1", PAY)  # Banking retiré, noté 0,90
    runner.invoke(app, ["run", *config])
    result = runner.invoke(app, ["learned", "thresholds", *config])
    assert result.exit_code == 0, result.output
    assert "🏦 Banking & Investments (par défaut 0,70)" in result.output
    assert "example.com" in result.output and "0,92" in result.output


def test_dry_run_catches_up_senders_and_shows_what_learning_changes(db):
    """Copie de la base du VPS (point d'étape 3.4.4) : les expéditeurs ne sont pas encore
    connus ; le passage à blanc les relit, puis applique ce qui est appris."""
    from fake_jev import FakeJev
    from test_runner import jev_client

    from mailsort.gmail import Gmail
    from mailsort.sorter import DryRun, learned_cell

    scripts = dict(SCRIPTS)
    scripts["Facture basse"] = {
        "choices": {TYPE_QUESTION: {"payments": 0.45, NONE_CHOICE: 0.55}},
        "nouls": {},
    }
    service = mailbox(
        messages={f"m{i}": gmail_message(f"m{i}", f"t{i}", Subject="Facture basse") for i in (5, 6)}
    )
    sort(service, db, fake=FakeJev(by_subject=scripts))
    service.set_labels("m5", PAY)
    sort(service, db, fake=FakeJev(by_subject=scripts))
    with db.transaction():
        db._conn.execute("DELETE FROM senders")
        db._conn.execute("DELETE FROM applied_labels WHERE message_id = 'm6'")
    dry = DryRun(Gmail(service), jev_client(FakeJev(by_subject=scripts)), db, CONFIG)
    assert dry.knowledge.entries == []
    report = dry.run(list(dry.list_messages(None, None)))
    assert report.learned_mails == 1
    assert report.learned == {"+payments": 1, "-to_review": 1}
    row = next(r for r in dry.rows if r.message_id == "m6")
    assert "seuil payments 0.43 (example.com)" in row.decision.learned
    names = " ".join
    assert learned_cell(row, names).startswith(
        "+payments -to_review : seuil payments 0.43 (example.com) | types copiés de m5"
    )
    # Un mail sans changement dû à l'apprentissage laisse la colonne vide.
    assert all(learned_cell(r, names) == "" for r in dry.rows if r.message_id != "m6")
