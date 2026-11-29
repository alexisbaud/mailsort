"""Événements pour la surveillance du VPS (vps-monitor), par le dossier de dépôt.

mailsort tourne dans un conteneur Docker : il ne parle pas directement à la surveillance. Il
écrit un petit fichier JSON par geste (format v1) dans son dossier de dépôt, monté sur
`/monitor` (variable `MAILSORT_MONITOR_DIR`). Le gardien du VPS relève ces fichiers toutes les
30 minutes, applique les règles anti-bruit et envoie les messages. Contrat complet :
documentation/Spec — Surveillance du VPS.md, section « Intégration des applications ».

- Sans `MAILSORT_MONITOR_DIR`, ou si le dossier n'existe pas (sur le Mac par exemple), rien
  n'est écrit.
- Aucune fonction ne lève d'exception : une erreur d'écriture va dans le journal, et le passage
  continue. Le code de sortie non nul d'un passage raté suffit au gardien pour le voir.
- L'écriture est locale et immédiate : fichier caché, puis renommage dans le même dossier (le
  reste du conteneur est en lecture seule, `/tmp` est un autre système de fichiers).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from mailsort.jev import cost_usd

if TYPE_CHECKING:
    from mailsort.db import Database

log = logging.getLogger("mailsort")

ENV_DIR = "MAILSORT_MONITOR_DIR"
FORMAT_VERSION = 1
MAX_FILE_BYTES = 16 * 1024
MAX_TITLE = 100
MAX_TEXT = 2000


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Monitor:
    """Écrit les événements de mailsort (source : mailsort) dans le dossier de dépôt."""

    def __init__(self, directory: Path | None):
        self.directory = directory

    @classmethod
    def from_env(cls) -> Monitor:
        raw = os.environ.get(ENV_DIR, "").strip()
        if not raw:
            return cls(None)
        directory = Path(raw)
        if not directory.is_dir():
            log.debug("Surveillance : dossier de dépôt %s absent, aucun événement écrit.", raw)
            return cls(None)
        return cls(directory)

    @property
    def enabled(self) -> bool:
        return self.directory is not None

    def write(self, event: dict[str, object]) -> bool:
        """Écrit un événement. Retourne False s'il n'a pas pu l'être (jamais d'exception)."""
        if self.directory is None:
            return False
        tmp: Path | None = None
        try:
            now = datetime.now(UTC)
            payload = {"v": FORMAT_VERSION, "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), **event}
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if len(data) > MAX_FILE_BYTES:
                raise ValueError(f"événement trop gros ({len(data)} octets)")
            name = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}.json"
            tmp = self.directory / f".{name}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
            try:
                os.write(fd, data)
                os.fchmod(fd, 0o640)  # quel que soit le masque de droits du conteneur
                os.fsync(fd)
            finally:
                os.close(fd)
            os.rename(tmp, self.directory / name)
            return True
        except Exception as exc:  # noqa: BLE001 — la surveillance ne fait jamais échouer un passage
            log.warning("Surveillance : événement non écrit (%s)", exc)
            if tmp is not None:
                with contextlib.suppress(OSError):
                    tmp.unlink()
            return False

    def heartbeat(self, duration: float | None = None) -> bool:
        event: dict[str, object] = {"type": "heartbeat"}
        if duration is not None:
            event["duration"] = round(float(duration), 3)
        return self.write(event)

    def alert(
        self, key: str, level: str, title: str, body: str, *, until_success: bool = False
    ) -> bool:
        return self.write(
            {
                "type": "alert",
                "key": key,
                "level": level,
                "title": _cut(title, MAX_TITLE),
                "body": _cut(body, MAX_TEXT),
                "until_success": bool(until_success),
            }
        )

    def resolve(self, key: str) -> bool:
        return self.write({"type": "resolve", "key": key})

    def summary(self, text: str, period: str = "week") -> bool:
        return self.write({"type": "summary", "text": _cut(text, MAX_TEXT), "period": period})


# ------------------------------------------------------------ messages de mailsort

GMAIL_AUTH_TITLE = "Accès Gmail perdu"
GMAIL_AUTH_BODY = (
    "Gmail refuse l'accès (jeton expiré, révoqué ou absent) : {cause}\n"
    "Le tri est arrêté : aucun mail n'est traité.\n"
    "À faire : `uv run mailsort auth` sur le Mac, puis copier token.json sur le VPS "
    "(README de mailsort, « Reconnecter Gmail »)."
)
STORAGE_TITLE = "Base illisible ou disque plein"
STORAGE_BODY = (
    "La base de mailsort ne s'ouvre pas ou ne peut plus écrire : {cause}\n"
    "Le tri est arrêté : aucun mail n'est traité.\n"
    "À faire : `df -h`, puis le journal de mailsort "
    "(sudo tail /srv/mailsort/data/logs/mailsort.log)."
)


PARIS = ZoneInfo("Europe/Paris")


def month_start(now: datetime) -> datetime:
    """Début du mois calendaire en cours, à l'heure de Paris."""
    local = now.astimezone(PARIS)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def week_summary(db: Database, now: datetime | None = None) -> str:
    """Résumé de la semaine pour les récapitulatifs du gardien (10 lignes au plus)."""
    now = now or datetime.now(UTC)
    week = db.run_totals_since(now - timedelta(days=7))
    corrections = db.corrections_since(now - timedelta(days=7))
    month = db.run_totals_since(month_start(now))
    spend = f"{cost_usd(month['input_tokens']):.2f}".replace(".", ",")
    return (
        f"7 derniers jours : {week['new']} mails triés · {corrections} corrections · "
        f"{week['runs']} passages\n"
        f"Dépense Jev du mois : {spend} $"
    )


def _first_line(text: str, limit: int = 300) -> str:
    line = text.strip().splitlines()[0] if text.strip() else "?"
    return _cut(line, limit)


def gmail_auth_lost(monitor: Monitor, cause: str) -> None:
    monitor.alert(
        "gmail-auth",
        "urgent",
        GMAIL_AUTH_TITLE,
        GMAIL_AUTH_BODY.format(cause=_first_line(cause)),
        until_success=True,
    )


def storage_failed(monitor: Monitor, cause: str) -> None:
    monitor.alert("storage", "urgent", STORAGE_TITLE, STORAGE_BODY.format(cause=_first_line(cause)))
