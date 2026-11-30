"""Coût, exploitation et gestion des erreurs (spec v2.1, corrections 7 et 8, « Gestion des
erreurs » ; plan J2, phases 2.3 et 2.4)."""

import gzip
import os
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from conftest import FIXED_NOW
from fake_gmail import gmail_message
from fake_jev import FakeJev
from test_cli import _real_setup, runner
from test_monitor import _events, spool  # noqa: F401 (fixture)
from test_runner import CONFIG, PAY, SCRIPTS, config_with, jev_client, mailbox, sort

from mailsort import jev
from mailsort.budget import MonthSpend, month_key, month_name
from mailsort.cli import app
from mailsort.db import Database
from mailsort.jev import JevError
from mailsort.runtime import LOG_WEEKS_KEPT, rotate_log, run_lock


@pytest.fixture
def db(tmp_path):
    database = Database.open(tmp_path / "mailsort.db")
    yield database
    database.close()


def limited(tmp_path, **limits):
    return config_with(tmp_path, lambda raw: raw.setdefault("limits", {}).update(limits))


# ============================================= correction 8 : rotation du journal


def write_log(directory: Path, day: date, text: str = "bilan") -> None:
    with (directory / "mailsort.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{day:%Y-%m-%d} 08:30:01,000 INFO {text}\n")


def test_log_rotates_each_week_even_with_short_runs(tmp_path):
    start = date(2026, 1, 5)  # un lundi
    for day in range(40 * 7):  # 3 passages par jour, de quelques secondes chacun
        today = start + timedelta(days=day)
        rotate_log(tmp_path, today)
        for _ in range(3):
            write_log(tmp_path, today)
    archives = sorted(p.name for p in tmp_path.glob("mailsort-*.log.gz"))
    assert len(archives) == LOG_WEEKS_KEPT
    assert archives[-1] == "mailsort-2026-W40.log.gz"  # la semaine précédente
    with gzip.open(tmp_path / archives[-1], "rt", encoding="utf-8") as handle:
        assert len(handle.read().splitlines()) == 21  # 7 jours × 3 passages
    current = (tmp_path / "mailsort.log").read_text(encoding="utf-8").splitlines()
    assert len(current) == 21


def test_log_rotation_waits_for_a_new_week(tmp_path):
    monday = date(2026, 11, 30)
    write_log(tmp_path, monday)
    assert rotate_log(tmp_path, monday + timedelta(days=6)) is None
    assert rotate_log(tmp_path, monday + timedelta(days=7)).name == "mailsort-2026-W49.log.gz"
    assert not (tmp_path / "mailsort.log").exists()


def test_log_rotation_after_weeks_without_runs(tmp_path):
    write_log(tmp_path, date(2026, 11, 2))
    archive = rotate_log(tmp_path, date(2026, 12, 21))
    assert archive.name == "mailsort-2026-W45.log.gz"


def test_old_size_based_logs_are_removed_after_six_months(tmp_path):
    old = tmp_path / "mailsort.log.3"
    recent = tmp_path / "mailsort.log.1"
    old.write_text("x")
    recent.write_text("x")
    stamp = time.time() - (LOG_WEEKS_KEPT * 7 + 1) * 86_400
    os.utime(old, (stamp, stamp))
    rotate_log(tmp_path, date(2026, 11, 30))
    assert not old.exists()
    assert recent.exists()


# ================================================ correction 7 : plafonds de coût


def test_month_is_counted_in_paris_time():
    # 1er décembre à 0 h 30 à Paris : encore le 30 novembre en UTC.
    assert month_key(1796081400) == "2026-12"  # 2026-11-30T23:30:00Z
    assert month_key(1796077800) == "2026-11"  # 2026-11-30T22:30:00Z (23 h 30 à Paris)
    assert month_name("2026-12") == "décembre 2026"


def test_each_jev_call_is_counted(db):
    service = mailbox()
    sort(service, db)
    spend = db.month_spend(month_key(FIXED_NOW))
    assert spend.jev_new == pytest.approx(jev.cost_usd(4 * 1000))
    assert spend.jev_background == 0


def test_per_pass_cap_leaves_the_rest_for_next_pass(db, tmp_path):
    config = limited(tmp_path, jev_mails_per_pass=3)
    service = mailbox()
    _, report, fake = sort(service, db, config=config)
    assert report.jev_mails == 3
    assert report.deferred == {"per_pass": 1}
    assert len(fake.requests) == 3
    _, report, _ = sort(service, db, config=config)
    assert report.jev_mails == 1
    assert not report.deferred


def test_new_mails_go_first_and_pass_the_budget(db, tmp_path):
    """Budget atteint : les nouveaux mails passent toujours ; le travail de fond attend."""
    service = mailbox()
    sort(service, db)
    with db.transaction():
        db.add_spend(month_key(FIXED_NOW), "jev", "background", 6.0)

    def reword(raw):  # nouvelle description : tous les types sont à renoter
        raw["labels"][0]["description"] += " Also: receipts."

    service.messages_by_id["m5"] = gmail_message("m5", "t5", Subject="Facture")
    _, report, fake = sort(service, db, config=config_with(tmp_path, reword))
    assert report.deferred == {"budget": 4}
    assert [r["state"]["subject"] for r in fake.requests] == ["Facture"]  # m5 seulement
    assert service.names_on("m5") == {PAY, "03-Domains/🏦 Banking & Investments"}
    assert db.month_spend(month_key(FIXED_NOW)).jev_new > 0


def test_hard_cap_stops_new_mails(db):
    service = mailbox()
    with db.transaction():
        db.add_spend(month_key(FIXED_NOW), "jev", "new", 15.0)
    _, report, fake = sort(service, db)
    assert report.deferred == {"hard_cap": 4}
    assert fake.requests == []
    assert db.message_ids() == []  # en attente, rien d'enregistré


def test_previous_month_does_not_count(db, monkeypatch):
    service = mailbox()
    with db.transaction():
        db.add_spend(month_key(FIXED_NOW), "jev", "new", 50.0)
    monkeypatch.setattr("mailsort.sorter._now", lambda: FIXED_NOW + 31 * 86_400)
    _, report, _ = sort(service, db)
    assert not report.deferred
    assert report.total == 4


def test_month_spend_thresholds():
    limits = CONFIG.limits
    assert not MonthSpend("2026-11", jev_new=4.99).budget_reached(limits)
    assert MonthSpend("2026-11", jev_new=3, jev_background=2).budget_reached(limits)
    assert not MonthSpend("2026-11", jev_new=14.99).hard_cap_reached(limits)
    assert MonthSpend("2026-11", jev_new=15).hard_cap_reached(limits)


# ================================================================ Jev en panne


def test_jev_down_leaves_mails_pending_and_the_run_succeeds(db):
    service = mailbox()
    sort(service, db)
    service.messages_by_id["m5"] = gmail_message("m5", "t5", Subject="Facture")
    service.messages_by_id["m6"] = gmail_message("m6", "t6", Subject="Promo")
    _, report, _ = sort(service, db, fake=FakeJev(failures=[503] * 100))
    assert report.stopped is None  # passage réussi : Gmail lu, corrections suivies
    assert report.jev_failures == 2
    assert report.total == 4  # les mails déjà notés sont traités normalement
    assert db.get_message("m5").status == "pending"  # en attente, pas en erreur
    assert "02-Actions/🤔 To Review" not in service.names_on("m5")


def test_jev_stops_being_called_after_repeated_failures(db):
    messages = {f"x{i}": gmail_message(f"x{i}", f"t{i}", Subject="Facture") for i in range(9)}
    service = mailbox(messages=messages)
    fake = FakeJev(failures=[503] * 1000)
    _, report, _ = sort(service, db, fake=fake)
    assert report.jev_failures == 5
    assert report.deferred["jev_down"] == 8  # 13 nouveaux mails, 5 essayés
    assert report.stopped is None


@pytest.mark.parametrize(
    "answer",
    [
        {"type": "choice", "probabilities": {"payments": 0.5, "none_of_the_above": 0.2}},
        {"type": "choice", "probabilities": {"payments": 1.4, "none_of_the_above": -0.4}},
    ],
    ids=["sum-not-1", "out-of-range"],
)
def test_malformed_choice_is_a_failure(answer):
    from mailsort.jev import _choice_probabilities

    with pytest.raises(JevError):
        _choice_probabilities("@types", answer, ["payments", "none_of_the_above"])


@pytest.mark.parametrize("value", [1.2, -0.1, True, "0.5"])
def test_malformed_noul_is_a_failure(value):
    from mailsort.jev import _noul_probability

    with pytest.raises(JevError):
        _noul_probability("banking", {"type": "noul", "noul": value})


def set_jev(monkeypatch, fake):
    monkeypatch.setattr(
        jev.JevClient,
        "from_env",
        classmethod(
            lambda cls: cls(
                "k", transport=fake.transport(), max_requests_per_second=0, sleep=lambda s: None
            )
        ),
    )


def test_jev_down_alert_after_three_passes_then_resolved(monkeypatch, tmp_path, spool):  # noqa: F811
    service, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    set_jev(monkeypatch, FakeJev(failures=[503] * 1000))
    for i in range(3):
        service.messages_by_id[f"n{i}"] = gmail_message(f"n{i}", "t1", Subject="Facture")
        result = runner.invoke(app, ["run", *config])
        assert result.exit_code == 0, result.output
    alerts = [e for e in _events(spool) if e["type"] == "alert"]
    assert [a["key"] for a in alerts] == ["jev-down"]
    assert alerts[0]["level"] == "important"
    assert [e["type"] for e in _events(spool)].count("heartbeat") == 4

    set_jev(monkeypatch, FakeJev(by_subject=SCRIPTS))
    for name in os.listdir(spool):
        os.remove(spool / name)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    assert [(e["type"], e.get("key")) for e in _events(spool)][:1] == [("resolve", "jev-down")]


# ============================================================= accès refusés


@pytest.mark.parametrize("status", [401, 402, 403])
def test_jev_access_refused_stops_with_code_1(monkeypatch, tmp_path, spool, status):  # noqa: F811
    _, _, config = _real_setup(monkeypatch, tmp_path)
    set_jev(monkeypatch, FakeJev(failures=[status]))
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 1
    (event,) = _events(spool)
    assert event["key"] == "jev-auth" and event["level"] == "urgent"
    assert event["until_success"] is True
    assert "TypeSafe" in event["body"]


def test_missing_jev_key_is_a_jev_auth_alert(monkeypatch, tmp_path, spool):  # noqa: F811
    _, _, config = _real_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(jev.JevClient, "from_env", classmethod(lambda cls: cls("", transport=None)))
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 1
    assert [e["key"] for e in _events(spool)] == ["jev-auth"]


# ===================================================== configuration invalide


def test_invalid_config_falls_back_to_last_good_copy(monkeypatch, tmp_path, spool):  # noqa: F811
    _, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    copy = Path(os.environ["MAILSORT_DB"]).parent / "labels.last-good.yaml"
    assert copy.exists()

    broken = tmp_path / "broken.yaml"
    good = Path(config[1]).read_text(encoding="utf-8")
    broken.write_text(good.replace("yes_no_min: 0.80", "yes_no_min: 2"))
    result = runner.invoke(app, ["run", "--config", str(broken)])
    assert result.exit_code == 0, result.output
    assert "dernière configuration valide" in result.output
    (alert,) = [e for e in _events(spool) if e["type"] == "alert"]
    assert alert["key"] == "config" and alert["level"] == "important"
    assert "broken.yaml" in alert["body"] and "ligne" in alert["body"]
    assert copy.read_text(encoding="utf-8") == Path(config[1]).read_text(encoding="utf-8")

    for name in os.listdir(spool):
        os.remove(spool / name)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    assert ("resolve", "config") in [(e["type"], e.get("key")) for e in _events(spool)]


def test_invalid_config_without_copy_stops_with_code_4(monkeypatch, tmp_path, spool):  # noqa: F811
    _, _, _ = _real_setup(monkeypatch, tmp_path)
    broken = tmp_path / "broken.yaml"
    broken.write_text("settings: [cassé")
    result = runner.invoke(app, ["run", "--config", str(broken)])
    assert result.exit_code == 4
    (event,) = _events(spool)
    assert event["key"] == "config"
    assert "arrêté" in event["body"]


# ================================================================== budgets


def test_budget_alerts_are_sent_then_resolved_next_month(monkeypatch, tmp_path, spool):  # noqa: F811
    _, _, config = _real_setup(monkeypatch, tmp_path)
    with Database.open(os.environ["MAILSORT_DB"]) as base, base.transaction():
        base.add_spend(month_key(FIXED_NOW), "jev", "new", 16.0)
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 0, result.output
    alerts = {e["key"]: e for e in _events(spool) if e["type"] == "alert"}
    assert alerts["jev-hard-cap"]["level"] == "urgent"
    assert alerts["jev-budget"]["level"] == "important"
    assert "16.00 $" in alerts["jev-hard-cap"]["body"]

    for name in os.listdir(spool):
        os.remove(spool / name)
    monkeypatch.setattr("mailsort.sorter._now", lambda: FIXED_NOW + 31 * 86_400)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    resolved = {e["key"] for e in _events(spool) if e["type"] == "resolve"}
    assert {"jev-hard-cap", "jev-budget"} <= resolved


def test_ordinary_run_sends_no_extra_resolution(monkeypatch, tmp_path, spool):  # noqa: F811
    _, _, config = _real_setup(monkeypatch, tmp_path)
    runner.invoke(app, ["run", *config])
    runner.invoke(app, ["run", *config])
    types = [(e["type"], e.get("key")) for e in _events(spool)]
    assert types == [("resolve", "storage"), ("heartbeat", None)] * 2


# ============================================================ mailsort status


def test_status_command(monkeypatch, tmp_path):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    assert runner.invoke(app, ["db", "backup"]).exit_code == 0
    with run_lock(Path(os.environ["MAILSORT_DB"])):  # pendant un passage
        result = runner.invoke(app, ["status", *config])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "Dernier passage réussi :" in out and "2 mails triés" in out
    assert "Dernière erreur : aucune" in out
    assert "Accès Gmail : OK" in out
    assert "Jev 0.00 $ sur 5 $" in out
    assert "Mails : 2 triés, 0 en attente" in out
    assert "Sauvegardes : 1" in out
    assert "Alertes ouvertes : aucune" in out


def test_status_shows_refused_gmail_access(monkeypatch, tmp_path):
    from fake_gmail import http_error

    _, _, config = _real_setup(
        monkeypatch, tmp_path, flaky={"labels.list": [http_error(401, "Invalid Credentials")]}
    )
    assert runner.invoke(app, ["run", *config]).exit_code == 1
    result = runner.invoke(app, ["status", *config])
    assert "Accès Gmail : REFUSÉ" in result.output
    assert "Dernière erreur :" in result.output


def test_status_without_base(monkeypatch, tmp_path):
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "Aucune base" in result.output


def test_status_does_not_connect_to_gmail(monkeypatch, tmp_path):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    runner.invoke(app, ["run", *config])
    from mailsort import gmail

    def forbidden(*args, **kwargs):
        raise AssertionError("status ne doit pas se connecter à Gmail")

    monkeypatch.setattr(gmail.Gmail, "connect", classmethod(forbidden))
    assert runner.invoke(app, ["status", *config]).exit_code == 0


# =================================================================== verrou


@pytest.mark.parametrize(
    "command",
    [
        ["run"],
        ["run", "--dry-run", "--no-review"],
        ["resort", "--all", "--yes"],
        ["eval", "--yes"],
        ["labels", "delete", "ancien", "--confirm"],
    ],
    ids=["run", "dry-run", "resort", "eval", "labels-delete"],
)
def test_every_writing_command_takes_the_lock(monkeypatch, tmp_path, command):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    with Database.open(os.environ["MAILSORT_DB"]) as base, base.transaction():
        base.set_gmail_label("ancien", "Label_x", "Ancien")
    with run_lock(Path(os.environ["MAILSORT_DB"])):
        result = runner.invoke(app, [*command, *config])
    assert result.exit_code != 0
    assert "déjà en cours" in result.output


@pytest.mark.parametrize("command", [["status"], ["corrections"], ["db", "backup"]])
def test_reading_commands_do_not_take_the_lock(monkeypatch, tmp_path, command):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    args = command if command[0] == "db" else [*command, *config]
    with run_lock(Path(os.environ["MAILSORT_DB"])):
        result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


# ================================================ passage à blanc de la synchronisation

SYNC_TABLES = ("applied_labels", "locks", "corrections", "intents", "trash_photo", "gmail_labels")


def snapshot(path):
    conn = sqlite3.connect(path)
    try:
        dump = {t: sorted(map(tuple, conn.execute(f"SELECT * FROM {t}"))) for t in SYNC_TABLES}
        dump["runs"] = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        return dump
    finally:
        conn.close()


def test_dry_run_shows_the_sync_without_writing_anything(monkeypatch, tmp_path):
    service, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *config]).exit_code == 0
    service.set_labels("m1", "01-Types/💳 Payments")  # Alexis retire Banking
    service.messages_by_id["m2"]["labelIds"].append("TRASH")
    service.messages_by_id["m3"] = gmail_message("m3", "t1", Subject="Facture")
    service.threads_by_id["t3"] = {"messages": []}
    service.messages_by_id["m4"] = gmail_message("m4", "t3", Subject="Moi", From="moi@exemple.fr")
    monkeypatch.setenv("MAILSORT_USER_EMAILS", "moi@exemple.fr")
    before = snapshot(os.environ["MAILSORT_DB"])
    service.calls.clear()

    result = runner.invoke(app, ["run", "--dry-run", "--all", "--no-review", "--yes", *config])
    assert result.exit_code == 0, result.output
    assert snapshot(os.environ["MAILSORT_DB"]) == before
    assert service.count("messages.modify") == 0
    assert service.count("labels.create") == 0
    out = result.output
    assert "Synchronisation : ce que le vrai passage ferait" in out
    assert "Corrections repérées : 1 (0 ajout(s), 1 retrait(s))" in out
    assert "retiré" in out and "Banking" in out
    assert "Mails de tes adresses, jamais triés : 1" in out
    sync_csv = next(tmp_path.glob("sync-dry-run-*.csv")).read_text(encoding="utf-8")
    assert "m1" in sync_csv and "retiré" in sync_csv

    # Le vrai passage fait ensuite exactement ce que l'aperçu annonçait.
    result = runner.invoke(app, ["run", *config])
    assert "1 corrections manuelles" in result.output


def test_preview_counts_labels_to_recreate(db):
    from mailsort.gmail import Gmail
    from mailsort.sorter import preview_sync

    service = mailbox()
    sort(service, db)
    service.labels().delete(userId="me", id=service.label_id(PAY)).execute()
    service.calls.clear()
    report = preview_sync(Gmail(service), jev_client(), db, CONFIG, None, None)
    assert report.sync.recreated == ["payments"]
    assert report.reposted["payments"] == 1
    assert report.corrections == []
    assert service.count("labels.create") == 0
    assert service.count("messages.modify") == 0
    assert db.gmail_labels()["payments"].gmail_id  # la base n'a pas oublié le lien


# ================================================= v2.1, correction 10 : quarantaine


def test_quarantine_alert_then_release_resolves_it(monkeypatch, tmp_path, spool):  # noqa: F811
    service, _, _ = _real_setup(monkeypatch, tmp_path)
    service.messages_by_id["m3"] = gmail_message("m3", "t1", Subject="Facture")
    config = config_with(
        tmp_path,
        lambda raw: raw.setdefault("learning", {}).update(mass_correction_threshold=1),
    )
    args = ["--config", str(tmp_path / "labels.yaml")]
    del config
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    service.set_labels("m1", PAY)
    service.set_labels("m3", PAY)
    result = runner.invoke(app, ["run", *args])
    assert result.exit_code == 0, result.output
    assert "2 corrections sur 🏦 Banking & Investments en quarantaine" in result.output
    alerts = [e for e in _events(spool) if e["type"] == "alert"]
    assert [(a["key"], a["level"]) for a in alerts] == [("quarantine:banking", "important")]
    status = runner.invoke(app, ["status", *args])
    assert "Quarantaine : banking 2" in status.output

    result = runner.invoke(app, ["corrections", "release", *args])
    assert result.exit_code == 0, result.output
    assert "2 correction(s) libérée(s)" in result.output
    assert ("resolve", "quarantine:banking") in [(e["type"], e.get("key")) for e in _events(spool)]
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    status = runner.invoke(app, ["status", *args])
    assert "Quarantaine" not in status.output
    assert "Seuils appris : 1" in status.output
    assert runner.invoke(app, ["corrections", "release", *args]).output.startswith("Aucune")
