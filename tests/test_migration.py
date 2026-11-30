"""Structure de la base, version 3 : corrections pensées pour l'apprentissage (plan J2, 2.1.4).

La base de départ est construite avec les migrations 1 et 2 telles qu'elles ont été livrées :
c'est le format réel de la base du VPS avant la v2.1."""

import sqlite3

import pytest

from mailsort.backup import BackupError, list_backups
from mailsort.db import _MIGRATIONS, SCHEMA_VERSION, Database, _split_sql


def make_v2_base(path):
    """Base au format de la version 2, avec un mail traité, un verrou et deux corrections."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    for version in (1, 2):
        for statement in _split_sql(_MIGRATIONS[version]):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")
    now = "2026-11-25T10:00:00+00:00"
    conn.execute(
        "INSERT INTO messages (id, thread_id, internal_date, first_seen_at, status)"
        " VALUES ('m1', 't1', 1000, ?, 'done')",
        (now,),
    )
    conn.execute(
        "INSERT INTO applied_labels (message_id, label_id, applied_at) VALUES ('m1', 'work', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO locks (message_id, label_id, present, locked_at)"
        " VALUES ('m1', 'banking', 0, ?)",
        (now,),
    )
    conn.executemany(
        "INSERT INTO corrections (message_id, label_id, action, probability,"
        " question_fingerprint, corrected_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("m1", "banking", "removed", 0.82, "fp-b", "2026-11-20T08:00:00+00:00"),
            ("m1", "family_friends", "added", 0.12, "fp-f", "2026-11-21T08:00:00+00:00"),
        ],
    )
    conn.commit()
    conn.close()


def test_schema_version_is_3():
    assert SCHEMA_VERSION == 3


def test_migration_v2_to_v3_keeps_everything(tmp_path):
    path = tmp_path / "mailsort.db"
    make_v2_base(path)
    with Database.open(path) as db:
        assert db.schema_version == 3
        assert db.known_message_ids() == {"m1"}
        assert db.applied_labels("m1") == {"work"}
        assert db.locks("m1") == {"banking": False}
        grouped = db.corrections_by_label()
    (banking,) = grouped["banking"]
    assert (banking.action, banking.probability, banking.question_fingerprint) == (
        "removed",
        0.82,
        "fp-b",
    )
    assert banking.corrected_at == "2026-11-20T08:00:00+00:00"
    assert banking.source == "gmail"
    assert banking.rule is None  # règle d'un retrait d'avant la v2.1 : inconnue
    assert not banking.has_text
    (family,) = grouped["family_friends"]
    assert family.rule == "manual"  # un ajout est toujours « posé à la main »


def test_migration_backs_up_first_with_old_version_name(tmp_path):
    path = tmp_path / "mailsort.db"
    make_v2_base(path)
    Database.open(path).close()
    (backup,) = list_backups(path)
    assert backup.name.endswith("-schema2.db")
    copy = sqlite3.connect(backup)
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 2
    assert copy.execute("SELECT COUNT(*) FROM corrections").fetchone()[0] == 2
    copy.close()
    # Déjà en version 3 : plus de sauvegarde à l'ouverture.
    Database.open(path).close()
    assert len(list_backups(path)) == 1


def test_new_base_needs_no_backup(tmp_path):
    path = tmp_path / "mailsort.db"
    Database.open(path).close()
    assert list_backups(path) == []


def test_failed_backup_leaves_base_untouched(tmp_path, monkeypatch):
    path = tmp_path / "mailsort.db"
    make_v2_base(path)

    def broken(*args, **kwargs):
        raise BackupError("disque plein")

    monkeypatch.setattr("mailsort.db.backup_database", broken)
    with pytest.raises(BackupError):
        Database.open(path)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()


def test_correction_survives_its_message(tmp_path):
    path = tmp_path / "mailsort.db"
    make_v2_base(path)
    with Database.open(path) as db:
        with db.transaction():
            db.forget_message("m1")
        assert set(db.corrections_by_label()) == {"banking", "family_friends"}


def test_correction_keeps_everything_for_learning(tmp_path):
    text = "Votre facture de novembre est disponible. " * 50
    with Database.open(tmp_path / "mailsort.db") as db:
        with db.transaction():
            db.add_message("m1", "t1", 1000)
            correction_id = db.record_correction(
                "m1",
                "payments",
                "removed",
                probability=0.45,
                question_fingerprint="fp-types",
                rule="pair",
                types_fingerprint="fp-types",
                clean_text=text,
            )
            db.record_correction(
                "m1",
                "deletable",
                "added",
                probability=0.4,
                question_fingerprint="fp-d",
                source="trash",
                rule="direct",
            )
        assert db.correction_text(correction_id) == text  # aller-retour à l'identique
        stored = db._conn.execute(
            "SELECT length(clean_text) FROM corrections WHERE id = ?", (correction_id,)
        ).fetchone()[0]
        assert stored < len(text.encode()) / 5  # compressé
        grouped = db.corrections_by_label()
    (payments,) = grouped["payments"]
    assert (payments.rule, payments.types_fingerprint, payments.has_text) == (
        "pair",
        "fp-types",
        True,
    )
    (deletable,) = grouped["deletable"]
    assert deletable.source == "trash"
    assert deletable.rule == "manual"  # un ajout n'a pas été posé par une règle


def test_cancelled_and_quarantined_corrections_are_set_aside(tmp_path):
    with Database.open(tmp_path / "mailsort.db") as db:
        with db.transaction():
            db.add_message("m1", "t1", 1000)
            first = db.record_correction(
                "m1", "work", "added", probability=0.2, question_fingerprint="fp"
            )
            second = db.record_correction(
                "m1", "banking", "added", probability=0.2, question_fingerprint="fp"
            )
            db.record_correction(
                "m1", "housing", "added", probability=0.2, question_fingerprint="fp"
            )
            db._conn.execute("UPDATE corrections SET cancelled_at = 'x' WHERE id = ?", (first,))
            db._conn.execute("UPDATE corrections SET quarantined_at = 'x' WHERE id = ?", (second,))
        assert list(db.corrections_by_label()) == ["housing"]


def test_rule_values_are_checked(tmp_path):
    with (
        Database.open(tmp_path / "mailsort.db") as db,
        pytest.raises(sqlite3.IntegrityError),
        db.transaction(),
    ):
        db.add_message("m1", "t1", 1000)
        db.record_correction(
            "m1", "work", "removed", probability=0.2, question_fingerprint="fp", rule="oops"
        )


def test_applied_labels_have_a_rule_column(tmp_path):
    with Database.open(tmp_path / "mailsort.db") as db:
        columns = {row[1] for row in db._conn.execute("PRAGMA table_info(applied_labels)")}
    assert "rule" in columns


def test_sync_pending_becomes_a_resync_intent(tmp_path):
    """Un mail resté « sync_pending » (écriture interrompue avant la v2.1) est repris une fois,
    comme une intention non confirmée."""
    path = tmp_path / "mailsort.db"
    make_v2_base(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE messages SET sync_pending = 1 WHERE id = 'm1'")
    conn.commit()
    conn.close()
    with Database.open(path) as db:
        assert db.pending_intents() == {"m1": [("*", "resync")]}
        columns = {row[1] for row in db._conn.execute("PRAGMA table_info(messages)")}
        assert "sync_pending" not in columns
        assert db.get_message("m1").from_user is None  # vérifié au prochain passage
        assert db.trash_photo() is None  # pas encore de photo de la corbeille
