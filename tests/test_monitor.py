"""Événements pour la surveillance du VPS : écriture du dossier de dépôt et branchement."""

import json
import os
import sqlite3
import stat
from datetime import datetime

import pytest
from test_cli import _real_setup, runner

from mailsort.cli import app
from mailsort.db import Database
from mailsort.monitor import MAX_TEXT, MAX_TITLE, Monitor


def _events(directory):
    """Événements déposés, dans l'ordre d'écriture (le nom commence par l'heure)."""
    names = sorted(p for p in os.listdir(directory) if not p.startswith("."))
    return [json.loads((directory / n).read_text(encoding="utf-8")) for n in names]


@pytest.fixture
def spool(tmp_path, monkeypatch):
    directory = tmp_path / "monitor"
    directory.mkdir()
    monkeypatch.setenv("MAILSORT_MONITOR_DIR", str(directory))
    return directory


# ================================================================ écriture


def test_disabled_without_variable_or_directory(monkeypatch, tmp_path):
    assert not Monitor.from_env().enabled
    monkeypatch.setenv("MAILSORT_MONITOR_DIR", str(tmp_path / "absent"))
    monitor = Monitor.from_env()
    assert not monitor.enabled
    assert monitor.heartbeat(3.0) is False


def test_writes_v1_files_atomically(spool):
    monitor = Monitor.from_env()
    assert monitor.heartbeat(12.3456)
    assert monitor.alert("gmail-auth", "urgent", "Titre é", "Corps", until_success=True)
    assert monitor.resolve("storage")

    files = sorted(os.listdir(spool))
    assert len(files) == 3
    assert not [f for f in files if f.startswith(".")]  # aucun fichier temporaire restant
    for name in files:
        assert name.endswith(".json")
        assert stat.S_IMODE((spool / name).stat().st_mode) == 0o640

    heartbeat, alert, resolve = _events(spool)
    assert heartbeat["v"] == 1 and heartbeat["type"] == "heartbeat"
    assert heartbeat["duration"] == 12.346
    assert datetime.strptime(heartbeat["ts"], "%Y-%m-%dT%H:%M:%SZ")
    assert alert == {
        "v": 1,
        "ts": alert["ts"],
        "type": "alert",
        "key": "gmail-auth",
        "level": "urgent",
        "title": "Titre é",
        "body": "Corps",
        "until_success": True,
    }
    assert resolve["key"] == "storage"
    assert "source" not in alert  # la source est imposée par le dossier


def test_long_texts_are_cut(spool):
    Monitor.from_env().alert("k", "important", "t" * 500, "b" * 5000)
    (event,) = _events(spool)
    assert len(event["title"]) == MAX_TITLE
    assert len(event["body"]) == MAX_TEXT
    assert event["body"].endswith("…")


def test_never_raises_when_directory_is_read_only(spool):
    spool.chmod(0o500)
    try:
        assert Monitor.from_env().heartbeat() is False
    finally:
        spool.chmod(0o700)
    assert os.listdir(spool) == []


# ================================================================ branchement


def test_successful_run_sends_heartbeat_and_no_summary(monkeypatch, tmp_path, spool):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 0, result.output
    events = _events(spool)
    # Seulement les pannes arrivent sur le téléphone : aucun résumé, aucune information.
    assert [e["type"] for e in events] == ["resolve", "heartbeat"]
    assert events[0]["key"] == "storage"
    assert events[1]["duration"] >= 0


def test_dry_run_and_resort_send_no_heartbeat(monkeypatch, tmp_path, spool):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", "--dry-run", "--no-review", *config]).exit_code == 0
    assert runner.invoke(app, ["resort", "--all", *config]).exit_code == 0
    assert _events(spool) == []


def test_gmail_auth_error_sends_alert_without_heartbeat(monkeypatch, tmp_path, spool):
    from fake_gmail import http_error

    _, _, config = _real_setup(
        monkeypatch, tmp_path, flaky={"labels.list": [http_error(401, "Invalid Credentials")]}
    )
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 1
    (event,) = _events(spool)
    assert event["type"] == "alert" and event["key"] == "gmail-auth"
    assert event["level"] == "urgent" and event["until_success"] is True
    assert "mailsort auth" in event["body"]


def test_missing_token_sends_gmail_auth_alert(monkeypatch, tmp_path, spool):
    _, _, config = _real_setup(monkeypatch, tmp_path)
    os.remove(os.environ["GOOGLE_TOKEN_FILE"])
    monkeypatch.setattr("mailsort.cli._interactive", lambda: False)
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 1
    assert [e["key"] for e in _events(spool)] == ["gmail-auth"]


def test_unreadable_database_sends_storage_alert(monkeypatch, tmp_path, spool):
    _, _, config = _real_setup(monkeypatch, tmp_path)

    def broken(cls, path):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(Database, "open", classmethod(broken))
    result = runner.invoke(app, ["run", *config])
    assert result.exit_code == 3  # stockage (v2.1)
    assert "Base illisible ou disque plein" in result.output
    (event,) = _events(spool)
    assert event["key"] == "storage" and event["level"] == "urgent"
    assert "file is not a database" in event["body"]


def test_quota_stop_sends_no_heartbeat(monkeypatch, tmp_path, spool):
    from fake_gmail import http_error

    _, _, config = _real_setup(
        monkeypatch,
        tmp_path,
        flaky={"messages.get": [http_error(403, "per day", reason="dailyLimitExceeded")]},
    )
    assert runner.invoke(app, ["run", *config]).exit_code == 2
    assert "heartbeat" not in [e["type"] for e in _events(spool)]
