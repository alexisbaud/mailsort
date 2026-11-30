"""Nouvelle version de `labels.yaml` ou du programme (plan J3, 3.6.1) : les 9 lignes du tableau
« Quand la nouvelle version modifie `labels.yaml` » de la spec v2."""

import pytest
from fake_jev import FakeJev
from test_runner import CONFIG, SCRIPTS, config_with, mailbox, sort

from mailsort.config import TYPE_QUESTION
from mailsort.versions import Learned, base_fingerprint

LEARNED = "Money the user holds at banks and brokers. Not: payments to merchants."
NOTE = "Monthly statements from this sender are banking."


@pytest.fixture
def db(tmp_path):
    from mailsort.db import Database

    database = Database.open(tmp_path / "mailsort.db")
    yield database
    database.close()


def learned_banking(db, *, description=LEARNED):
    with db.transaction():
        db.add_version(
            "banking",
            description=description,
            sender_notes={"example.com": NOTE},
            base_fingerprint=base_fingerprint(CONFIG.by_id["banking"]),
            origin="claude",
        )


def label(raw, label_id):
    return next(lb for lb in raw["labels"] if lb["id"] == label_id)


def edited(tmp_path, change):
    return config_with(tmp_path, change)


def first_runs(db):
    """Deux passages : la photo de labels.yaml est prise, une version apprise existe."""
    service = mailbox()
    sort(service, db)
    learned_banking(db)
    sort(service, db)
    return service


def questions(fake):
    return [q for r in fake.requests for q in r["questions"]]


def test_no_change_keeps_everything(db):
    service = first_runs(db)
    runner, report, fake = sort(service, db)
    assert report.upgrade == []
    assert fake.requests == []
    (version,) = db.label_versions("banking")
    assert version.status == "active" and version.description == LEARNED


def test_changed_description_wins_and_keeps_notes(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "banking")["description"] = "Alexis's new text. Not: anything else."

    config = edited(tmp_path, change)
    runner, report, fake = sort(service, db, config=config)
    versions = db.label_versions("banking")
    assert [(v.version, v.status, v.origin) for v in versions] == [
        (1, "archived", "claude"),
        (2, "active", "labels_yaml"),
    ]
    assert versions[1].description is None
    assert versions[1].sender_notes == {"example.com": NOTE}
    assert any("la tienne l'emporte" in line for line in report.upgrade)
    assert runner.config.by_id["banking"].description.startswith("Alexis's new text")
    assert "banking" in questions(fake)  # mails renotés pour ce label


def test_learned_text_copied_into_labels_yaml_is_adopted_without_jev(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "banking")["description"] = LEARNED

    _, report, fake = sort(service, db, config=edited(tmp_path, change))
    versions = db.label_versions("banking")
    assert versions[-1].origin == "adopted" and versions[-1].description is None
    assert any("adoptée" in line for line in report.upgrade)
    assert "banking" not in questions(fake)


def test_renamed_label_keeps_everything(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "banking")["name"] = "🏦 Bank"

    _, report, _ = sort(service, db, config=edited(tmp_path, change))
    assert any("nom modifié" in line for line in report.upgrade)
    (version,) = db.label_versions("banking")
    assert version.status == "active" and version.description == LEARNED


def test_removed_label_archives_its_version(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "banking")["enabled"] = False

    config = edited(tmp_path, change)
    _, report, _ = sort(service, db, config=config)
    (version,) = db.label_versions("banking")
    assert version.status == "archived"
    assert any("label retiré" in line for line in report.upgrade)
    assert Learned.load(db, CONFIG).notes == {}


def test_family_change_is_a_removal_then_an_addition(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "banking")["family"] = "action"

    _, report, _ = sort(service, db, config=edited(tmp_path, change))
    (version,) = db.label_versions("banking")
    assert version.status == "archived"
    assert any("traité comme un nouveau label" in line for line in report.upgrade)


def test_default_threshold_change_recomputes_learned_thresholds(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "banking")["threshold"] = 0.8

    _, report, _ = sort(service, db, config=edited(tmp_path, change))
    assert any("seuil par défaut" in line and "recalculés" in line for line in report.upgrade)
    (version,) = db.label_versions("banking")
    assert version.status == "active"


def test_removed_type_asks_all_profiles_again(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "support")["enabled"] = False

    _, report, fake = sort(service, db, config=edited(tmp_path, change))
    assert any("types modifiés (-support)" in line for line in report.upgrade)
    assert questions(fake).count(TYPE_QUESTION) == len(mailbox().messages_by_id)


def test_modified_forbidden_pair_restarts_its_exceptions(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        label(raw, "payments").setdefault("never_with", []).append("support")

    _, report, _ = sort(service, db, config=edited(tmp_path, change))
    assert ("payments", "support") in db.pair_resets()
    assert any("paire payments + support interdite" in line for line in report.upgrade)


def test_type_rule_fractions_change(db, tmp_path):
    service = first_runs(db)

    def change(raw):
        raw["settings"]["types"]["primary_pair_sum"] = 0.85

    _, report, _ = sort(service, db, config=edited(tmp_path, change))
    assert any("règles des types modifiées" in line for line in report.upgrade)


def test_new_jev_model_asks_everything_again_corrected_mails_first(db):
    from test_runner import PAY

    service = first_runs(db)
    service.set_labels("m1", PAY)  # m1 corrigé (Banking retiré)
    sort(service, db)
    fake = FakeJev(by_subject=SCRIPTS, model="jev-2.0.0")
    from mailsort.gmail import Gmail
    from mailsort.jev import JevClient
    from mailsort.sorter import Runner

    client = JevClient(
        "k",
        model="jev-2.0.0",
        transport=fake.transport(),
        max_requests_per_second=0,
        sleep=lambda s: None,
    )
    runner = Runner(Gmail(service), client, db, CONFIG)
    report = runner.run(runner.prepare(None, None))
    assert any("version de Jev" in line for line in report.upgrade)
    subjects = [r["state"]["subject"] for r in fake.requests]
    assert subjects[0] == "Facture"  # le mail corrigé d'abord
    assert len(subjects) == len(mailbox().messages_by_id)
