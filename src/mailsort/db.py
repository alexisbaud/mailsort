"""Base SQLite de mailsort.

Elle garde, pour chaque message : les réponses de Jev (probabilités et empreinte de la question),
les labels posés par le programme, l'empreinte des règles utilisée, les verrous et les
corrections manuelles. Elle garde aussi le lien entre chaque label du fichier et son label Gmail.

Confidentialité : pour les mails non corrigés, **aucun texte** n'y est stocké (ni corps, ni objet,
ni expéditeur), seulement des identifiants Gmail, des probabilités et des labels. Pour un mail
corrigé à la main, le texte nettoyé (celui envoyé à Jev) est gardé, compressé, avec la
correction (v2.1, correction 6) : il sert à réévaluer le mail quand il a disparu de Gmail.

Avant chaque changement de structure, la base est sauvegardée dans `backups/` (nommée d'après la
version de structure qu'elle avait), pour qu'un retour à la version précédente du programme
retrouve une base qu'il sait lire.

Les méthodes d'écriture ne valident rien elles-mêmes : on les regroupe dans
`with db.transaction():`, qui valide tout ou annule tout.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from mailsort.backup import backup_database
from mailsort.budget import MonthSpend
from mailsort.config import SECONDARY_TYPE_QUESTION, TYPE_QUESTION

SCHEMA_VERSION = 3

_MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE messages (
        id                TEXT PRIMARY KEY,         -- identifiant Gmail du message
        thread_id         TEXT NOT NULL,
        internal_date     INTEGER,                  -- date Gmail en ms, pour trier
        first_seen_at     TEXT NOT NULL,
        status            TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'done', 'error')),
        processed_at      TEXT,
        rules_fingerprint TEXT,                     -- règles utilisées pour la dernière décision
        review_reasons    TEXT NOT NULL DEFAULT '[]',  -- JSON : raisons de 🤔 To Review
        last_error        TEXT
    );
    CREATE INDEX messages_thread ON messages (thread_id);
    CREATE INDEX messages_status ON messages (status);

    -- Réponses de Jev : une ligne par message et par question.
    -- question : '@types', '@types:secondary' ou l'id d'un label oui/non.
    CREATE TABLE answers (
        message_id    TEXT NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
        question      TEXT NOT NULL,
        fingerprint   TEXT NOT NULL,
        probabilities TEXT NOT NULL,                -- JSON {option: probabilité}
        asked_at      TEXT NOT NULL,
        PRIMARY KEY (message_id, question)
    );
    CREATE INDEX answers_question ON answers (question, fingerprint);

    -- Labels que le programme considère comme posés par lui sur chaque message.
    CREATE TABLE applied_labels (
        message_id TEXT NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
        label_id   TEXT NOT NULL,
        applied_at TEXT NOT NULL,
        PRIMARY KEY (message_id, label_id)
    );
    CREATE INDEX applied_labels_label ON applied_labels (label_id);

    -- Corrections manuelles devenues verrous : jamais modifiés ensuite par le programme.
    CREATE TABLE locks (
        message_id TEXT NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
        label_id   TEXT NOT NULL,
        present    INTEGER NOT NULL CHECK (present IN (0, 1)),
        locked_at  TEXT NOT NULL,
        PRIMARY KEY (message_id, label_id)
    );

    -- Historique des corrections, matière pour améliorer les descriptions.
    CREATE TABLE corrections (
        id                   INTEGER PRIMARY KEY,
        message_id           TEXT NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
        label_id             TEXT NOT NULL,
        action               TEXT NOT NULL CHECK (action IN ('added', 'removed')),
        probability          REAL,                  -- probabilité donnée par Jev pour ce label
        question_fingerprint TEXT,
        corrected_at         TEXT NOT NULL
    );
    CREATE INDEX corrections_label ON corrections (label_id);

    -- Lien entre un label (ou un parent) et son label Gmail, pour suivre les renommages.
    -- key : id du label, ou 'parent:<famille>'.
    CREATE TABLE gmail_labels (
        key        TEXT PRIMARY KEY,
        gmail_id   TEXT NOT NULL,
        name       TEXT NOT NULL,                   -- nom complet actuellement dans Gmail
        created_at TEXT NOT NULL
    );

    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY,
        mode        TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        stats       TEXT,                           -- JSON : compteurs du bilan
        error       TEXT
    );

    -- Valeurs diverses, par exemple le dernier historyId Gmail.
    CREATE TABLE state (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    2: """
    -- 1 entre l'enregistrement des labels voulus et la fin de leur écriture dans Gmail : si le
    -- passage s'interrompt entre les deux, le suivant sait que l'écart entre la base et Gmail
    -- vient de lui, et non d'une correction manuelle.
    ALTER TABLE messages ADD COLUMN sync_pending INTEGER NOT NULL DEFAULT 0;
    """,
    3: """
    -- Corrections pensées pour l'apprentissage (spec v2) : elles survivent à leur mail (plus de
    -- clé étrangère vers messages) et gardent tout ce qui servira aux calculs.
    CREATE TABLE corrections_v3 (
        id                   INTEGER PRIMARY KEY,
        message_id           TEXT NOT NULL,
        label_id             TEXT NOT NULL,
        action               TEXT NOT NULL CHECK (action IN ('added', 'removed')),
        source               TEXT NOT NULL DEFAULT 'gmail'
                             CHECK (source IN ('gmail', 'trash')),
        probability          REAL,                  -- note de Jev au moment de la correction
        question_fingerprint TEXT,
        rule                 TEXT                   -- règle qui a posé le label (NULL : inconnue)
                             CHECK (rule IN ('direct', 'pair', 'secondary', 'manual')),
        types_fingerprint    TEXT,                  -- version du profil de types utilisée
        clean_text           BLOB,                  -- texte nettoyé envoyé à Jev, compressé (zlib)
        corrected_at         TEXT NOT NULL,
        cancelled_at         TEXT,                  -- geste annulé, ou mail sorti de la corbeille
        quarantined_at       TEXT                   -- corrections en masse (v2.1, correction 10)
    );
    INSERT INTO corrections_v3 (id, message_id, label_id, action, source, probability,
                                question_fingerprint, rule, corrected_at)
        SELECT id, message_id, label_id, action, 'gmail', probability, question_fingerprint,
               CASE action WHEN 'added' THEN 'manual' END, corrected_at
        FROM corrections;
    DROP TABLE corrections;
    ALTER TABLE corrections_v3 RENAME TO corrections;
    CREATE INDEX corrections_label ON corrections (label_id);
    CREATE INDEX corrections_message ON corrections (message_id);

    -- Règle qui a posé chaque label (direct, pair, secondary) : un retrait par Alexis devient
    -- un refus de cette règle. NULL pour les labels posés avant la version 3.
    ALTER TABLE applied_labels ADD COLUMN rule TEXT;

    -- Intentions (v2.1, correction 1) : écrites avant chaque écriture dans Gmail, effacées une
    -- fois Gmail mis à jour. Au passage suivant, une intention restante est vérifiée dans
    -- Gmail et la base remise d'accord : jamais prise pour une correction.
    -- label_id '*' et action 'resync' : tout le mail à remettre d'accord (ancien sync_pending).
    CREATE TABLE intents (
        message_id TEXT NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
        label_id   TEXT NOT NULL,
        action     TEXT NOT NULL CHECK (action IN ('add', 'remove', 'resync')),
        created_at TEXT NOT NULL,
        PRIMARY KEY (message_id, label_id)
    );
    INSERT INTO intents (message_id, label_id, action, created_at)
        SELECT id, '*', 'resync', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
        FROM messages WHERE sync_pending = 1;
    ALTER TABLE messages DROP COLUMN sync_pending;

    -- Mail envoyé depuis une des adresses d'Alexis (v2.1, correction 4) : jamais trié ni
    -- appris. NULL : pas encore vérifié.
    ALTER TABLE messages ADD COLUMN from_user INTEGER;

    -- Photo de la corbeille à la fin du dernier passage réussi (v2.1, correction 9).
    CREATE TABLE trash_photo (
        message_id TEXT PRIMARY KEY
    );

    -- Dépense par mois calendaire (heure de Paris), par service et par sorte de travail
    -- (v2.1, correction 7) : nouveaux mails, ou travail de fond.
    CREATE TABLE spend (
        month   TEXT NOT NULL,
        service TEXT NOT NULL CHECK (service IN ('jev', 'claude')),
        kind    TEXT NOT NULL CHECK (kind IN ('new', 'background')),
        usd     REAL NOT NULL DEFAULT 0,
        calls   INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (month, service, kind)
    );
    """,
}

Status = Literal["pending", "done", "error"]
CorrectionAction = Literal["added", "removed"]
CorrectionSource = Literal["gmail", "trash"]
CorrectionRule = Literal["direct", "pair", "secondary", "manual"]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class MessageRecord:
    id: str
    thread_id: str
    internal_date: int | None
    first_seen_at: str
    status: Status
    processed_at: str | None
    rules_fingerprint: str | None
    review_reasons: tuple[str, ...]
    last_error: str | None
    from_user: bool | None = None
    """Mail envoyé depuis une des adresses d'Alexis ; None : pas encore vérifié."""


@dataclass(frozen=True)
class Answer:
    question: str
    fingerprint: str
    probabilities: dict[str, float]
    asked_at: str


@dataclass(frozen=True)
class Correction:
    message_id: str
    label_id: str
    action: CorrectionAction
    probability: float | None
    question_fingerprint: str | None
    corrected_at: str
    source: CorrectionSource = "gmail"
    rule: CorrectionRule | None = None
    types_fingerprint: str | None = None
    has_text: bool = False
    cancelled_at: str | None = None
    quarantined_at: str | None = None


@dataclass(frozen=True)
class GmailLabel:
    key: str
    gmail_id: str
    name: str


class Database:
    def __init__(self, connection: sqlite3.Connection):
        self._conn = connection

    # ------------------------------------------------------------ ouverture

    @classmethod
    def open(cls, path: str | Path) -> Database:
        """Ouvre (ou crée) la base et applique les migrations manquantes."""
        # Les PRAGMA sont sans effet dans une transaction : on les applique en mode autocommit,
        # puis on passe en transactions explicites.
        connection = sqlite3.connect(str(path), autocommit=True, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            connection.execute("PRAGMA journal_mode = WAL")
        connection.autocommit = False
        db = cls(connection)
        version = db.schema_version
        if str(path) != ":memory:" and 0 < version < SCHEMA_VERSION:
            # Avant de changer la structure : une copie que la version en place sait lire. Si
            # elle échoue (BackupError), la base n'est pas touchée.
            backup_database(Path(path), tag=f"schema{version}")
        db._migrate()
        return db

    @classmethod
    def open_readonly(cls, path: str | Path) -> Database:
        """Ouvre la base en lecture seule, sans migration (`mailsort status`). Refuse une base
        dont la structure n'est pas celle de ce programme."""
        uri = f"file:{quote(str(Path(path).resolve()))}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, autocommit=True, timeout=30)
        connection.row_factory = sqlite3.Row
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            connection.close()
            raise RuntimeError(
                f"base en version {version}, le programme attend la version {SCHEMA_VERSION} "
                "(elle est mise à jour au prochain passage)"
            )
        return cls(connection)

    def copy_to(self, path: str | Path) -> None:
        """Copie cohérente de la base (passage à blanc de la synchronisation)."""
        target = sqlite3.connect(str(path))
        try:
            self._conn.backup(target)
        finally:
            target.close()

    def _migrate(self) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"base en version {version}, plus récente que le programme ({SCHEMA_VERSION})"
            )
        for target in range(version + 1, SCHEMA_VERSION + 1):
            with self.transaction():
                for statement in _split_sql(_MIGRATIONS[target]):
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA user_version = {target}")

    @property
    def schema_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Valide toutes les écritures du bloc, ou aucune en cas d'exception."""
        try:
            yield
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

    # ------------------------------------------------------------ messages

    def add_message(self, message_id: str, thread_id: str, internal_date: int | None) -> bool:
        """Enregistre un message vu pour la première fois. Renvoie False s'il était connu."""
        cursor = self._conn.execute(
            "INSERT INTO messages (id, thread_id, internal_date, first_seen_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (message_id, thread_id, internal_date, _now()),
        )
        return cursor.rowcount == 1

    def get_message(self, message_id: str) -> MessageRecord | None:
        row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return _message(row) if row else None

    def known_message_ids(self) -> set[str]:
        return {row[0] for row in self._conn.execute("SELECT id FROM messages")}

    def message_ids(self, status: Status | None = None) -> list[str]:
        """Identifiants des messages, du plus récent au plus ancien."""
        query = "SELECT id FROM messages"
        params: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY internal_date DESC, id"
        return [row[0] for row in self._conn.execute(query, params)]

    def forget_message(self, message_id: str) -> None:
        """Oublie un message (supprimé de Gmail) et tout ce qui s'y rattache."""
        self._conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))

    def mark_error(self, message_id: str, error: str, *, keep_pending: bool = False) -> None:
        """Note une erreur. Un mail déjà classé le reste (ses labels sont toujours valables) :
        seul un mail jamais classé passe en statut « error », sauf avec `keep_pending` (Jev
        n'a pas pu le noter : il reste « en attente », v2.1)."""
        if keep_pending:
            self._conn.execute(
                "UPDATE messages SET last_error = ? WHERE id = ?", (error, message_id)
            )
            return
        self._conn.execute(
            "UPDATE messages SET status = CASE WHEN status = 'done' THEN 'done' ELSE 'error' END,"
            " last_error = ? WHERE id = ?",
            (error, message_id),
        )

    def messages(self) -> dict[str, MessageRecord]:
        """Tous les messages connus, par identifiant."""
        return {row["id"]: _message(row) for row in self._conn.execute("SELECT * FROM messages")}

    def set_from_user(self, message_id: str, value: bool) -> None:
        self._conn.execute(
            "UPDATE messages SET from_user = ? WHERE id = ?", (int(value), message_id)
        )

    def reset_from_user(self) -> None:
        """Les adresses d'Alexis ont changé : chaque mail sera vérifié de nouveau."""
        self._conn.execute("UPDATE messages SET from_user = NULL")

    def user_threads(self) -> set[str]:
        """Fils qui contiennent un mail envoyé depuis une des adresses d'Alexis."""
        rows = self._conn.execute("SELECT DISTINCT thread_id FROM messages WHERE from_user = 1")
        return {row[0] for row in rows}

    # ------------------------------------------------------------ intentions

    def add_intents(
        self,
        message_id: str,
        add: Iterable[str] = (),
        remove: Iterable[str] = (),
        *,
        resync: bool = False,
    ) -> None:
        """Enregistre ce que le programme s'apprête à écrire dans Gmail pour ce mail."""
        now = _now()
        rows = [(message_id, label_id, "add", now) for label_id in sorted(add)]
        rows += [(message_id, label_id, "remove", now) for label_id in sorted(remove)]
        if resync:
            rows.append((message_id, "*", "resync", now))
        self._conn.executemany(
            "INSERT INTO intents (message_id, label_id, action, created_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (message_id, label_id) DO UPDATE SET"
            " action = excluded.action, created_at = excluded.created_at",
            rows,
        )

    def confirm_intents(self, message_id: str) -> None:
        """Gmail est à jour pour ce mail : ses intentions sont effacées."""
        self._conn.execute("DELETE FROM intents WHERE message_id = ?", (message_id,))

    def pending_intents(self) -> dict[str, list[tuple[str, str]]]:
        """Intentions non confirmées, par mail : [(label, action)]."""
        result: dict[str, list[tuple[str, str]]] = {}
        rows = self._conn.execute(
            "SELECT message_id, label_id, action FROM intents ORDER BY message_id, label_id"
        )
        for row in rows:
            result.setdefault(row[0], []).append((row[1], row[2]))
        return result

    # ------------------------------------------------------------ dépenses

    def add_spend(self, month: str, service: str, kind: str, usd: float, calls: int = 1) -> None:
        self._conn.execute(
            "INSERT INTO spend (month, service, kind, usd, calls) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (month, service, kind) DO UPDATE SET"
            " usd = usd + excluded.usd, calls = calls + excluded.calls",
            (month, service, kind, usd, calls),
        )

    def month_spend(self, month: str) -> MonthSpend:
        rows = self._conn.execute(
            "SELECT service, kind, usd FROM spend WHERE month = ?", (month,)
        ).fetchall()
        values = {(row[0], row[1]): float(row[2]) for row in rows}
        return MonthSpend(
            month=month,
            jev_new=values.get(("jev", "new"), 0.0),
            jev_background=values.get(("jev", "background"), 0.0),
            claude=sum(v for (service, _), v in values.items() if service == "claude"),
        )

    # ------------------------------------------------------------ photo de la corbeille

    def trash_photo(self) -> set[str] | None:
        """Mails à la corbeille à la fin du dernier passage réussi ; None : aucune photo."""
        if self.get_state("trash_photo_at") is None:
            return None
        return {row[0] for row in self._conn.execute("SELECT message_id FROM trash_photo")}

    def save_trash_photo(self, message_ids: Iterable[str]) -> None:
        self._conn.execute("DELETE FROM trash_photo")
        self._conn.executemany(
            "INSERT INTO trash_photo (message_id) VALUES (?)", [(i,) for i in set(message_ids)]
        )
        self.set_state("trash_photo_at", _now())

    # ------------------------------------------------------------ réponses de Jev

    def save_answer(
        self,
        message_id: str,
        question: str,
        fingerprint: str,
        probabilities: Mapping[str, float],
    ) -> None:
        """Enregistre une réponse de Jev. Une nouvelle réponse au choix de type invalide le
        second passage, qui en dépend."""
        if question == TYPE_QUESTION:
            self._conn.execute(
                "DELETE FROM answers WHERE message_id = ? AND question = ?",
                (message_id, SECONDARY_TYPE_QUESTION),
            )
        self._conn.execute(
            "INSERT INTO answers (message_id, question, fingerprint, probabilities, asked_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (message_id, question) DO UPDATE SET"
            " fingerprint = excluded.fingerprint, probabilities = excluded.probabilities,"
            " asked_at = excluded.asked_at",
            (message_id, question, fingerprint, json.dumps(dict(probabilities)), _now()),
        )

    def answers(self, message_id: str) -> dict[str, Answer]:
        rows = self._conn.execute(
            "SELECT question, fingerprint, probabilities, asked_at FROM answers"
            " WHERE message_id = ?",
            (message_id,),
        )
        return {
            row["question"]: Answer(
                question=row["question"],
                fingerprint=row["fingerprint"],
                probabilities=json.loads(row["probabilities"]),
                asked_at=row["asked_at"],
            )
            for row in rows
        }

    def messages_needing_question(self, question: str, fingerprint: str) -> list[str]:
        """Messages sans réponse à cette question, ou avec une réponse d'une ancienne version."""
        rows = self._conn.execute(
            "SELECT m.id FROM messages m"
            " LEFT JOIN answers a ON a.message_id = m.id AND a.question = ?"
            " WHERE a.fingerprint IS NULL OR a.fingerprint != ?"
            " ORDER BY m.internal_date DESC, m.id",
            (question, fingerprint),
        )
        return [row[0] for row in rows]

    # ------------------------------------------------------------ décisions

    def save_decision(
        self,
        message_id: str,
        labels: Iterable[str],
        *,
        rules_fingerprint: str,
        review_reasons: Iterable[str] = (),
        rules: Mapping[str, str] | None = None,
    ) -> None:
        """Enregistre les labels posés par le programme (remplace les précédents), avec la
        règle qui a posé chacun (`rules`, facultatif)."""
        self.save_applied(message_id, labels, rules=rules)
        now = _now()
        cursor = self._conn.execute(
            "UPDATE messages SET status = 'done', processed_at = ?, rules_fingerprint = ?,"
            " review_reasons = ?, last_error = NULL WHERE id = ?",
            (now, rules_fingerprint, json.dumps(list(review_reasons)), message_id),
        )
        if cursor.rowcount != 1:
            raise KeyError(f"message inconnu : {message_id}")

    def save_applied(
        self,
        message_id: str,
        labels: Iterable[str],
        *,
        rules: Mapping[str, str] | None = None,
    ) -> None:
        """Remplace les labels posés par le programme, sans toucher au reste du message. Une
        règle donnée dans `rules` remplace celle qui était enregistrée."""
        now = _now()
        labels = set(labels)
        rules = rules or {}
        current = self.applied_labels(message_id)
        for label_id in current - labels:
            self._conn.execute(
                "DELETE FROM applied_labels WHERE message_id = ? AND label_id = ?",
                (message_id, label_id),
            )
        self._conn.executemany(
            "INSERT INTO applied_labels (message_id, label_id, applied_at, rule)"
            " VALUES (?, ?, ?, ?)",
            [(message_id, i, now, rules.get(i)) for i in sorted(labels - current)],
        )
        self._conn.executemany(
            "UPDATE applied_labels SET rule = ? WHERE message_id = ? AND label_id = ?",
            [(rules[i], message_id, i) for i in sorted(labels & current) if i in rules],
        )

    def applied_rules(self, message_id: str) -> dict[str, str | None]:
        """Règle qui a posé chaque label du programme sur ce mail (None : inconnue)."""
        rows = self._conn.execute(
            "SELECT label_id, rule FROM applied_labels WHERE message_id = ?", (message_id,)
        )
        return {row[0]: row[1] for row in rows}

    def all_applied_labels(self) -> dict[str, set[str]]:
        """Labels posés par le programme, pour chaque message qui en a."""
        result: dict[str, set[str]] = {}
        for row in self._conn.execute("SELECT message_id, label_id FROM applied_labels"):
            result.setdefault(row[0], set()).add(row[1])
        return result

    def applied_labels(self, message_id: str) -> set[str]:
        rows = self._conn.execute(
            "SELECT label_id FROM applied_labels WHERE message_id = ?", (message_id,)
        )
        return {row[0] for row in rows}

    def messages_with_label(self, label_id: str) -> list[str]:
        """Messages sur lesquels le programme a posé ce label."""
        rows = self._conn.execute(
            "SELECT message_id FROM applied_labels WHERE label_id = ? ORDER BY message_id",
            (label_id,),
        )
        return [row[0] for row in rows]

    def messages_with_stale_rules(self, rules_fingerprint: str) -> list[str]:
        """Messages déjà traités avec d'autres règles que celles d'aujourd'hui."""
        rows = self._conn.execute(
            "SELECT id FROM messages WHERE status = 'done' AND rules_fingerprint != ?"
            " ORDER BY internal_date DESC, id",
            (rules_fingerprint,),
        )
        return [row[0] for row in rows]

    def label_counts(self) -> dict[str, int]:
        """Nombre de messages par label posé par le programme."""
        rows = self._conn.execute(
            "SELECT label_id, COUNT(*) FROM applied_labels GROUP BY label_id ORDER BY label_id"
        )
        return {row[0]: row[1] for row in rows}

    # ------------------------------------------------------------ verrous et corrections

    def set_lock(self, message_id: str, label_id: str, present: bool) -> None:
        self._conn.execute(
            "INSERT INTO locks (message_id, label_id, present, locked_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (message_id, label_id) DO UPDATE SET"
            " present = excluded.present, locked_at = excluded.locked_at",
            (message_id, label_id, int(present), _now()),
        )

    def delete_lock(self, message_id: str, label_id: str) -> None:
        self._conn.execute(
            "DELETE FROM locks WHERE message_id = ? AND label_id = ?", (message_id, label_id)
        )

    def all_locks(self) -> dict[str, dict[str, bool]]:
        result: dict[str, dict[str, bool]] = {}
        for row in self._conn.execute("SELECT message_id, label_id, present FROM locks"):
            result.setdefault(row[0], {})[row[1]] = bool(row[2])
        return result

    def locks(self, message_id: str) -> dict[str, bool]:
        rows = self._conn.execute(
            "SELECT label_id, present FROM locks WHERE message_id = ?", (message_id,)
        )
        return {row[0]: bool(row[1]) for row in rows}

    def record_correction(
        self,
        message_id: str,
        label_id: str,
        action: CorrectionAction,
        *,
        probability: float | None,
        question_fingerprint: str | None,
        source: CorrectionSource = "gmail",
        rule: CorrectionRule | None = None,
        types_fingerprint: str | None = None,
        clean_text: str | None = None,
    ) -> int:
        """Enregistre une correction ; renvoie son identifiant. `clean_text` est compressé."""
        cursor = self._conn.execute(
            "INSERT INTO corrections (message_id, label_id, action, source, probability,"
            " question_fingerprint, rule, types_fingerprint, clean_text, corrected_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                label_id,
                action,
                source,
                probability,
                question_fingerprint,
                rule if action == "removed" else "manual",
                types_fingerprint,
                _compress(clean_text),
                _now(),
            ),
        )
        return int(cursor.lastrowid or 0)

    def active_correction(self, message_id: str, label_id: str) -> tuple[int, str] | None:
        """Dernière correction en vigueur (non annulée) d'Alexis dans Gmail sur ce mail et ce
        label : (identifiant, action)."""
        row = self._conn.execute(
            "SELECT id, action FROM corrections WHERE message_id = ? AND label_id = ?"
            " AND source = 'gmail' AND cancelled_at IS NULL ORDER BY id DESC LIMIT 1",
            (message_id, label_id),
        ).fetchone()
        return (int(row[0]), str(row[1])) if row else None

    def cancel_correction(self, correction_id: int) -> None:
        """Geste annulé (v2.1, correction 5) : la correction ne compte plus et son texte est
        effacé. La ligne reste, pour l'historique."""
        self._conn.execute(
            "UPDATE corrections SET cancelled_at = ?, clean_text = NULL WHERE id = ?",
            (_now(), correction_id),
        )

    def corrections_size(self) -> int:
        """Place prise par les textes gardés avec les corrections, en octets."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(length(clean_text)), 0) FROM corrections"
        ).fetchone()
        return int(row[0])

    def correction_text(self, correction_id: int) -> str | None:
        """Texte nettoyé gardé avec une correction, décompressé."""
        row = self._conn.execute(
            "SELECT clean_text FROM corrections WHERE id = ?", (correction_id,)
        ).fetchone()
        return _decompress(row[0]) if row else None

    def corrections_by_label(self) -> dict[str, list[Correction]]:
        """Corrections en vigueur (ni annulées, ni en quarantaine), groupées par label, les plus
        récentes d'abord."""
        rows = self._conn.execute(
            "SELECT message_id, label_id, action, probability, question_fingerprint,"
            " corrected_at, source, rule, types_fingerprint,"
            " clean_text IS NOT NULL AS has_text, cancelled_at, quarantined_at"
            " FROM corrections WHERE cancelled_at IS NULL AND quarantined_at IS NULL"
            " ORDER BY label_id, corrected_at DESC, id DESC"
        )
        grouped: dict[str, list[Correction]] = {}
        for row in rows:
            data = dict(row)
            data["has_text"] = bool(data["has_text"])
            grouped.setdefault(row["label_id"], []).append(Correction(**data))
        return grouped

    # ------------------------------------------------------------ labels Gmail

    def set_gmail_label(self, key: str, gmail_id: str, name: str) -> None:
        self._conn.execute(
            "INSERT INTO gmail_labels (key, gmail_id, name, created_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (key) DO UPDATE SET gmail_id = excluded.gmail_id, name = excluded.name",
            (key, gmail_id, name, _now()),
        )

    def gmail_labels(self) -> dict[str, GmailLabel]:
        rows = self._conn.execute("SELECT key, gmail_id, name FROM gmail_labels ORDER BY key")
        return {row["key"]: GmailLabel(**dict(row)) for row in rows}

    def delete_gmail_label(self, key: str) -> None:
        self._conn.execute("DELETE FROM gmail_labels WHERE key = ?", (key,))

    def forget_applied(self, message_id: str, label_id: str) -> None:
        """Le programme a retiré lui-même ce label de ce mail (pas une correction)."""
        self._conn.execute(
            "DELETE FROM applied_labels WHERE message_id = ? AND label_id = ?",
            (message_id, label_id),
        )

    def forget_label(self, label_id: str) -> None:
        """Le label a disparu de Gmail : plus aucun mail ne le porte. On oublie qu'il était posé
        et les verrous qui le concernent (l'historique des corrections est gardé)."""
        self._conn.execute("DELETE FROM applied_labels WHERE label_id = ?", (label_id,))
        self._conn.execute("DELETE FROM locks WHERE label_id = ?", (label_id,))

    # ------------------------------------------------------------ passages et état

    def start_run(self, mode: str) -> int:
        cursor = self._conn.execute(
            "INSERT INTO runs (mode, started_at) VALUES (?, ?)", (mode, _now())
        )
        return int(cursor.lastrowid or 0)

    def finish_run(
        self, run_id: int, stats: Mapping[str, object], error: str | None = None
    ) -> None:
        self._conn.execute(
            "UPDATE runs SET finished_at = ?, stats = ?, error = ? WHERE id = ?",
            (_now(), json.dumps(dict(stats), ensure_ascii=False), error, run_id),
        )

    def last_run(self) -> dict[str, object] | None:
        row = self._conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        run = dict(row)
        run["stats"] = json.loads(run["stats"]) if run["stats"] else None
        return run

    def last_runs(self) -> tuple[dict[str, object] | None, dict[str, object] | None]:
        """Dernier vrai passage réussi (fini sans erreur ni arrêt) et dernier passage en
        erreur, s'il est plus récent."""

        def load(row: sqlite3.Row | None) -> dict[str, object] | None:
            if row is None:
                return None
            run = dict(row)
            run["stats"] = json.loads(run["stats"]) if run["stats"] else None
            return run

        ok = self._conn.execute(
            "SELECT * FROM runs WHERE mode = 'run' AND finished_at IS NOT NULL"
            " AND error IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        failed = self._conn.execute(
            "SELECT * FROM runs WHERE error IS NOT NULL AND id > ? ORDER BY id DESC LIMIT 1",
            (ok["id"] if ok else 0,),
        ).fetchone()
        return load(ok), load(failed)

    def message_counts(self) -> dict[str, int]:
        """Mails triés, en attente (jamais triés), et venant des adresses d'Alexis."""
        row = self._conn.execute(
            "SELECT"
            " SUM(CASE WHEN from_user = 1 THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN COALESCE(from_user, 0) = 0 AND status = 'done' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN COALESCE(from_user, 0) = 0 AND status != 'done' THEN 1 ELSE 0 END)"
            " FROM messages"
        ).fetchone()
        return {"own": row[0] or 0, "done": row[1] or 0, "pending": row[2] or 0}

    def corrections_count(self) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM corrections WHERE cancelled_at IS NULL"
            ).fetchone()[0]
        )

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _message(row: sqlite3.Row) -> MessageRecord:
    data = dict(row)
    data["review_reasons"] = tuple(json.loads(data["review_reasons"]))
    if data.get("from_user") is not None:
        data["from_user"] = bool(data["from_user"])
    return MessageRecord(**data)


def _compress(text: str | None) -> bytes | None:
    return None if text is None else zlib.compress(text.encode("utf-8"), 9)


def _decompress(blob: bytes | None) -> str | None:
    return None if blob is None else zlib.decompress(blob).decode("utf-8")


def _split_sql(script: str) -> list[str]:
    """Découpe un script de migration en instructions (sans `;` dans les chaînes)."""
    lines = [line.split("--", 1)[0] for line in script.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
