"""Sauvegarde de la base : `mailsort db backup` et le module backup (plan J2, 2.1.2)."""

import os
import sqlite3
import threading
import time

import pytest
from test_cli import runner

from mailsort.backup import BackupError, backup_database, list_backups
from mailsort.cli import app
from mailsort.db import SCHEMA_VERSION, Database


@pytest.fixture
def base(tmp_path):
    path = tmp_path / "mailsort.db"
    with Database.open(path) as db, db.transaction():
        for i in range(50):
            db.add_message(f"m{i}", f"t{i}", i)
    return path


def _count(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    finally:
        conn.close()


def test_backup_is_a_verified_standalone_copy(base):
    result = backup_database(base)
    assert result.path.parent == base.parent / "backups"
    assert result.path.name.startswith("mailsort-") and result.path.suffix == ".db"
    assert oct(result.path.stat().st_mode & 0o777) == "0o600"
    assert oct((base.parent / "backups").stat().st_mode & 0o777) == "0o700"
    assert _count(result.path) == 50
    conn = sqlite3.connect(result.path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"  # un seul fichier
    conn.close()
    assert not [p for p in os.listdir(result.path.parent) if p.startswith(".")]


def test_no_base_is_not_an_error(tmp_path):
    assert backup_database(tmp_path / "absent.db") is None
    assert not (tmp_path / "backups").exists()


def test_keeps_only_the_most_recent(base, monkeypatch):
    stamps = iter(f"2026113{d}T080000Z" for d in range(10))  # noms tous différents

    class FakeNow:
        @staticmethod
        def now(tz):
            class Stamp:
                def strftime(self, fmt):
                    return next(stamps)

            return Stamp()

    monkeypatch.setattr("mailsort.backup.datetime", FakeNow)
    for _ in range(4):
        result = backup_database(base, keep=3)
    names = [p.name for p in list_backups(base)]
    assert names == [
        "mailsort-20261131T080000Z.db",
        "mailsort-20261132T080000Z.db",
        "mailsort-20261133T080000Z.db",
    ]
    assert [p.name for p in result.removed] == ["mailsort-20261130T080000Z.db"]


def test_same_second_does_not_overwrite(base):
    first = backup_database(base)
    second = backup_database(base)
    assert first.path != second.path
    assert len(list_backups(base)) == 2


def test_base_is_opened_read_only_and_never_migrated(base):
    """Une base d'une version plus récente se sauvegarde quand même, sans être modifiée."""
    conn = sqlite3.connect(base)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    conn.close()
    before = base.read_bytes()
    result = backup_database(base)
    assert base.read_bytes() == before
    copy = sqlite3.connect(result.path)
    assert copy.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 5
    copy.close()


def test_backup_during_a_write_sees_a_consistent_state(base):
    """Une transaction en cours (passage en train d'écrire) ne bloque pas la sauvegarde, et la
    copie ne contient que ce qui était validé."""
    writer = sqlite3.connect(base)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO messages (id, thread_id, first_seen_at) VALUES ('new', 't', 'now')")
    done = threading.Event()
    results = []

    def run():
        results.append(backup_database(base))
        done.set()

    thread = threading.Thread(target=run)
    thread.start()
    assert done.wait(10), "la sauvegarde a attendu la fin de l'écriture"
    writer.commit()
    writer.close()
    thread.join()
    assert _count(results[0].path) == 50
    assert _count(base) == 51


def test_corrupt_base_fails_and_keeps_nothing(tmp_path):
    path = tmp_path / "mailsort.db"
    path.write_bytes(b"ceci n'est pas une base SQLite" * 200)
    with pytest.raises(BackupError):
        backup_database(path)
    assert list_backups(path) == []
    assert os.listdir(tmp_path / "backups") == []


def test_integrity_failure_keeps_nothing(base, monkeypatch):
    monkeypatch.setattr("mailsort.backup._integrity", lambda conn: ["*** page 3 corrompue"])
    with pytest.raises(BackupError, match="non intègre"):
        backup_database(base)
    assert list_backups(base) == []
    assert not [p for p in os.listdir(base.parent / "backups") if p.startswith(".")]


def test_stale_temporary_files_are_cleaned(base):
    directory = base.parent / "backups"
    directory.mkdir()
    stale = directory / ".mailsort-20261101T000000Z.db.tmp"
    fresh = directory / ".mailsort-20261130T000000Z.db.tmp"
    stale.write_bytes(b"x")
    fresh.write_bytes(b"x")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    backup_database(base)
    assert not stale.exists()
    assert fresh.exists()  # peut-être une sauvegarde en cours


# --------------------------------------------------------------- commande


def test_command_backs_up(base, monkeypatch):
    monkeypatch.setenv("MAILSORT_DB", str(base))
    result = runner.invoke(app, ["db", "backup"])
    assert result.exit_code == 0, result.output
    assert "Sauvegarde vérifiée" in result.output
    assert len(list_backups(base)) == 1


def test_command_without_base_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILSORT_DB", str(tmp_path / "absent.db"))
    result = runner.invoke(app, ["db", "backup"])
    assert result.exit_code == 0
    assert "rien à sauvegarder" in result.output


def test_command_keep_option(base, monkeypatch):
    monkeypatch.setenv("MAILSORT_DB", str(base))
    for _ in range(3):
        assert runner.invoke(app, ["db", "backup", "--keep", "2"]).exit_code == 0
    assert len(list_backups(base)) == 2


def test_command_failure_exits_with_storage_code(tmp_path, monkeypatch):
    path = tmp_path / "mailsort.db"
    path.write_bytes(b"pas une base" * 500)
    monkeypatch.setenv("MAILSORT_DB", str(path))
    result = runner.invoke(app, ["db", "backup"])
    assert result.exit_code == 3
    assert "Sauvegarde impossible" in result.output


def test_command_does_not_take_the_run_lock(base, monkeypatch):
    from mailsort.runtime import run_lock

    monkeypatch.setenv("MAILSORT_DB", str(base))
    with run_lock(base):
        assert runner.invoke(app, ["db", "backup"]).exit_code == 0
