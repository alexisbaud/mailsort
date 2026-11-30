"""Sauvegardes de la base (`mailsort db backup`, et avant chaque changement de structure).

- **À chaud** : l'API de sauvegarde de SQLite copie une image cohérente de la base, même si un
  passage est en train d'écrire (mode WAL : la lecture ne bloque pas l'écriture). Aucun verrou
  n'est pris : un déploiement n'attend jamais la fin d'un passage.
- **Sans rien modifier** : la base est ouverte en lecture seule, et la copie ne lit pas sa
  structure. Elle marche donc aussi sur une base d'une version plus récente du programme, ce qui
  permet le retour arrière.
- **Vérifiée** : la copie passe `PRAGMA integrity_check` avant d'être gardée.
- **Rangée** : `<dossier de la base>/backups/mailsort-<date UTC>[-<étiquette>].db`, droits 600 ;
  seules les `keep` plus récentes sont gardées (10 par défaut).

Les sauvegardes contiennent les mêmes données que la base : elles restent à côté d'elle (sur le
VPS, `/srv/mailsort/data`, accessible au seul conteneur).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

log = logging.getLogger("mailsort")

BACKUP_DIR_NAME = "backups"
DEFAULT_KEEP = 10
PREFIX = "mailsort-"
STALE_TMP_SECONDS = 3600


class BackupError(Exception):
    """La sauvegarde n'a pas pu être faite ou vérifiée."""


@dataclass(frozen=True)
class Backup:
    path: Path
    size: int
    removed: tuple[Path, ...]
    """Anciennes sauvegardes effacées pour n'en garder que `keep`."""


def backup_dir(db_path: Path) -> Path:
    return db_path.parent / BACKUP_DIR_NAME


def list_backups(db_path: Path) -> list[Path]:
    """Sauvegardes existantes, de la plus ancienne à la plus récente."""
    directory = backup_dir(db_path)
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob(f"{PREFIX}*.db") if p.is_file())


def backup_database(
    db_path: str | Path, *, keep: int = DEFAULT_KEEP, tag: str | None = None
) -> Backup | None:
    """Sauvegarde la base. Renvoie None s'il n'y a encore aucune base (rien à sauvegarder).

    Lève `BackupError` si la copie échoue ou si elle n'est pas intègre : rien n'est alors gardé.
    """
    if keep < 1:
        raise ValueError("keep doit valoir au moins 1")
    db_path = Path(db_path)
    if not db_path.exists():
        return None
    directory = backup_dir(db_path)
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        _remove_stale_tmp(directory)
        target = _target_name(directory, tag)
        tmp = directory / f".{target.name}.tmp"
        try:
            _copy(db_path, tmp)
            tmp.chmod(0o600)
            os.replace(tmp, target)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
        removed = _rotate(db_path, keep)
        size = target.stat().st_size
    except BackupError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise BackupError(f"sauvegarde impossible : {exc}") from exc
    log.info("Sauvegarde de la base : %s (%d octets)", target.name, size)
    return Backup(path=target, size=size, removed=tuple(removed))


def _target_name(directory: Path, tag: str | None) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{PREFIX}{stamp}" + (f"-{tag}" if tag else "")
    target = directory / f"{base}.db"
    counter = 2
    while target.exists():  # deux sauvegardes dans la même seconde
        target = directory / f"{base}-{counter}.db"
        counter += 1
    return target


def _copy(source: Path, tmp: Path) -> None:
    uri = f"file:{quote(str(source.resolve()))}?mode=ro"
    src = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        dest = sqlite3.connect(str(tmp))
        try:
            src.backup(dest)  # tout d'un coup : une seule image cohérente
            # Une copie autonome, en un seul fichier (la base d'origine est en mode WAL).
            dest.execute("PRAGMA journal_mode = DELETE")
            result = _integrity(dest)
            if result != ["ok"]:
                raise BackupError(f"copie non intègre : {'; '.join(result[:5])}")
        finally:
            dest.close()
    finally:
        src.close()


def _integrity(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("PRAGMA integrity_check")]


def _rotate(db_path: Path, keep: int) -> list[Path]:
    backups = list_backups(db_path)
    removed = backups[:-keep]
    for path in removed:
        path.unlink(missing_ok=True)
    return removed


def _remove_stale_tmp(directory: Path) -> None:
    """Restes d'une sauvegarde interrompue (une sauvegarde en cours ne dure pas une heure)."""
    limit = time.time() - STALE_TMP_SECONDS
    for path in directory.glob(f".{PREFIX}*.tmp"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < limit:
                path.unlink()
