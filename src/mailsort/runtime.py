"""Ce qui entoure un passage : verrou (un seul passage à la fois), journal et arrêt propre.

- Le verrou est un fichier `<base>.lock` verrouillé par le système (`flock`) : il est libéré
  automatiquement si le programme s'arrête, même brutalement. Un second passage lancé pendant le
  premier s'arrête aussitôt sans rien toucher.
- Le journal (`MAILSORT_LOG_DIR/mailsort.log`) garde le bilan de chaque passage et les erreurs.
  Il ne contient que des identifiants de mails, jamais leur contenu. Il tourne chaque semaine
  (v2.1, correction 8) : au premier lancement d'une nouvelle semaine, le journal de la semaine
  précédente est compressé (`mailsort-2026-W48.log.gz`) ; les 26 plus récents sont gardés
  (6 mois). La rotation se fait au démarrage de chaque commande, ce qui marche même si le
  programme ne tourne que quelques secondes, 3 fois par jour.
- Un arrêt demandé par le système (SIGTERM, par exemple un redémarrage du serveur) est traité
  comme Ctrl+C : le mail en cours est abandonné proprement, la base reste cohérente.
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import logging
import os
import re
import shutil
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from types import FrameType

LOG_FILE = "mailsort.log"
LOG_WEEKS_KEPT = 26
ARCHIVE_PATTERN = re.compile(r"^mailsort-(\d{4})-W(\d{2})(?:-\d+)?\.log\.gz$")
OLD_SIZE_BACKUP = re.compile(r"^mailsort\.log\.\d+$")
"""Fichiers de l'ancienne rotation par taille (avant la v2.1) : effacés après 26 semaines."""


class AlreadyRunning(Exception):
    """Un autre passage tient le verrou."""


@contextmanager
def run_lock(db_path: Path) -> Iterator[None]:
    """Garantit qu'un seul passage utilise cette base à la fois."""
    path = db_path.with_name(db_path.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunning(
                f"Un passage est déjà en cours (verrou {path}). Celui-ci s'arrête sans rien faire."
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def log_dir() -> Path:
    return Path(os.environ.get("MAILSORT_LOG_DIR") or "logs")


def _iso_week(day: date) -> tuple[int, int]:
    year, week, _ = day.isocalendar()
    return year, week


def _log_start(path: Path) -> date:
    """Jour de la première ligne du journal (sinon, de sa dernière modification)."""
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
        return datetime.strptime(first[:10], "%Y-%m-%d").date()
    except (OSError, ValueError):
        return datetime.fromtimestamp(path.stat().st_mtime).date()


def _archive_key(path: Path) -> tuple[int, int, str]:
    match = ARCHIVE_PATTERN.match(path.name)
    assert match is not None
    return int(match[1]), int(match[2]), path.name


def rotate_log(directory: Path, today: date | None = None) -> Path | None:
    """Compresse le journal s'il a commencé une semaine précédente, puis ne garde que les
    `LOG_WEEKS_KEPT` archives les plus récentes. Renvoie l'archive créée, s'il y en a une."""
    today = today or date.today()
    current = directory / LOG_FILE
    archive: Path | None = None
    if current.exists() and current.stat().st_size > 0:
        started = _log_start(current)
        if _iso_week(started) != _iso_week(today):
            year, week = _iso_week(started)
            archive = directory / f"mailsort-{year}-W{week:02d}.log.gz"
            counter = 2
            while archive.exists():  # semaine déjà archivée (journal recommencé entre-temps)
                archive = directory / f"mailsort-{year}-W{week:02d}-{counter}.log.gz"
                counter += 1
            tmp = archive.with_name(f".{archive.name}.tmp")
            try:
                with current.open("rb") as source, gzip.open(tmp, "wb") as target:
                    shutil.copyfileobj(source, target)
                os.replace(tmp, archive)
                current.unlink()
            except FileNotFoundError:  # une autre commande vient de tourner le journal
                with contextlib.suppress(OSError):
                    tmp.unlink()
                archive = None
    archives = sorted(
        (p for p in directory.iterdir() if ARCHIVE_PATTERN.match(p.name)), key=_archive_key
    )
    for old in archives[:-LOG_WEEKS_KEPT]:
        old.unlink(missing_ok=True)
    limit = time.time() - LOG_WEEKS_KEPT * 7 * 86_400
    for old in directory.iterdir():
        if OLD_SIZE_BACKUP.match(old.name) and old.stat().st_mtime < limit:
            old.unlink(missing_ok=True)
    return archive


_today: Callable[[], date] = date.today


def setup_logging() -> logging.Logger:
    """Journal du logger « mailsort » dans `MAILSORT_LOG_DIR/mailsort.log` (une seule fois par
    processus), après la rotation hebdomadaire."""
    logger = logging.getLogger("mailsort")
    directory = log_dir()
    target = (directory / LOG_FILE).resolve()
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler):
            if Path(handler.baseFilename) == target:
                return logger
            logger.removeHandler(handler)  # autre dossier de journal : on le remplace
            handler.close()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        rotate_log(directory, _today())
    except OSError as exc:  # la rotation ne doit jamais empêcher un passage
        logger.warning("Rotation du journal impossible : %s", exc)
    handler = logging.FileHandler(target, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


@contextmanager
def stop_on_sigterm() -> Iterator[None]:
    """Transforme SIGTERM en KeyboardInterrupt le temps du bloc."""

    def handler(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGTERM, handler)
    except ValueError:  # hors du fil principal (tests) : rien à faire
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
