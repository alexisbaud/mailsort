"""Événements pour la surveillance du VPS (vps-monitor), par le dossier de dépôt.

mailsort tourne dans un conteneur Docker : il ne parle pas directement à la surveillance. Il
écrit un petit fichier JSON par geste (format v1) dans son dossier de dépôt, monté sur
`/monitor` (variable `MAILSORT_MONITOR_DIR`). Le gardien du VPS relève ces fichiers toutes les
30 minutes, applique les règles anti-bruit et n'envoie sur le téléphone que les pannes.
Contrat complet : documentation/Spec — Surveillance du VPS.md, section « Intégration des
applications ».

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
from datetime import UTC, datetime
from pathlib import Path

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


# ------------------------------------------------------------ messages de mailsort

GMAIL_AUTH_TITLE = "Accès Gmail perdu"
GMAIL_AUTH_BODY = (
    "Gmail refuse l'accès (jeton expiré, révoqué ou absent) : {cause}\n"
    "Le tri est arrêté : aucun mail n'est traité.\n"
    "À faire : `uv run mailsort auth` sur le Mac, puis copier token.json sur le VPS "
    "(README de mailsort, « Reconnecter Gmail »)."
)
JEV_AUTH_TITLE = "Accès Jev refusé"
JEV_AUTH_BODY = (
    "Jev refuse l'accès (clé refusée ou crédit épuisé) : {cause}\n"
    "Le tri est arrêté : aucun mail n'est traité.\n"
    "À faire : vérifier la clé et le crédit dans la console TypeSafe, puis TYPESAFE_API_KEY "
    "dans /srv/mailsort/.env."
)
JEV_DOWN_TITLE = "Jev ne répond plus"
JEV_DOWN_BODY = (
    "Aucun appel à Jev n'a réussi depuis {passes} passages : {cause}\n"
    "Les nouveaux mails attendent et seront triés dès que Jev répondra.\n"
    "À faire : rien ; si cela dure, regarder l'état du service TypeSafe."
)
JEV_BUDGET_TITLE = "Budget Jev du mois atteint"
JEV_BUDGET_BODY = (
    "Dépense Jev de {month} : {spent:.2f} $ sur {budget:g} $.\n"
    "Le travail de fond (nouvelles notations) attend le mois prochain ; les nouveaux mails "
    "sont toujours triés.\n"
    "À faire : rien, ou relever limits.jev_monthly_budget_usd dans labels.yaml."
)
JEV_HARD_CAP_TITLE = "Plafond de sécurité Jev atteint"
JEV_HARD_CAP_BODY = (
    "Dépense Jev de {month} : {spent:.2f} $, plafond de sécurité {cap:g} $.\n"
    "Même les nouveaux mails attendent le mois prochain.\n"
    "À faire : vérifier le journal de mailsort, un emballement est probable "
    "(sudo tail -n 200 /srv/mailsort/data/logs/mailsort.log)."
)
CONFIG_TITLE = "Configuration invalide"
CONFIG_BODY = (
    "{where} est invalide : {errors}\n"
    "{consequence}\n"
    "À faire : corriger le fichier et la ligne indiqués."
)
QUARANTINE_TITLE = "Corrections en masse mises de côté"
QUARANTINE_BODY = (
    "{count} corrections sur {label} en un seul passage : elles restent sur tes mails, mais "
    "n'apprennent rien (quarantaine).\n"
    "À faire : si c'étaient de vraies corrections, `mailsort corrections release` sur le VPS "
    "(site mailsort run --rm mailsort corrections release) ; sinon rien, l'alerte se ferme "
    "seule dans 7 jours."
)
CLAUDE_DOWN_TITLE = "Claude ne répond plus"
CLAUDE_DOWN_BODY = (
    "Les {failures} derniers appels à Claude pour les dossiers d'apprentissage ont échoué : "
    "{cause}\n"
    "Le tri continue normalement ; les dossiers attendent dans la file.\n"
    "À faire : vérifier ANTHROPIC_API_KEY et le crédit de l'API Claude si cela dure."
)
CLAUDE_BUDGET_TITLE = "Budget Claude du mois atteint"
CLAUDE_BUDGET_BODY = (
    "Dépense Claude de {month} : {spent:.2f} $ sur {budget:g} $.\n"
    "Les dossiers d'apprentissage attendent le mois prochain ; le tri continue.\n"
    "À faire : rien, ou relever limits.claude_monthly_budget_usd dans labels.yaml."
)
STORAGE_TITLE = "Base illisible ou disque plein"
STORAGE_BODY = (
    "La base de mailsort ne s'ouvre pas ou ne peut plus écrire : {cause}\n"
    "Le tri est arrêté : aucun mail n'est traité.\n"
    "À faire : `df -h`, puis le journal de mailsort "
    "(sudo tail /srv/mailsort/data/logs/mailsort.log)."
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


def jev_auth_refused(monitor: Monitor, cause: str) -> None:
    monitor.alert(
        "jev-auth",
        "urgent",
        JEV_AUTH_TITLE,
        JEV_AUTH_BODY.format(cause=_first_line(cause)),
        until_success=True,
    )


def quarantine(monitor: Monitor, label_id: str, label_name: str, count: int) -> None:
    monitor.alert(
        f"quarantine:{label_id}",
        "important",
        QUARANTINE_TITLE,
        QUARANTINE_BODY.format(count=count, label=label_name),
    )


def jev_down(monitor: Monitor, passes: int, cause: str) -> None:
    monitor.alert(
        "jev-down",
        "important",
        JEV_DOWN_TITLE,
        JEV_DOWN_BODY.format(passes=passes, cause=_first_line(cause)),
    )


def jev_budget(monitor: Monitor, month: str, spent: float, budget: float) -> None:
    monitor.alert(
        "jev-budget",
        "important",
        JEV_BUDGET_TITLE,
        JEV_BUDGET_BODY.format(month=month, spent=spent, budget=budget),
    )


def jev_hard_cap(monitor: Monitor, month: str, spent: float, cap: float) -> None:
    monitor.alert(
        "jev-hard-cap",
        "urgent",
        JEV_HARD_CAP_TITLE,
        JEV_HARD_CAP_BODY.format(month=month, spent=spent, cap=cap),
    )


def config_invalid(monitor: Monitor, where: str, errors: list[str], *, fallback: bool) -> None:
    consequence = (
        "Le tri continue avec la dernière configuration valide."
        if fallback
        else "Le tri est arrêté : aucune configuration de secours utilisable."
    )
    monitor.alert(
        "config",
        "important",
        CONFIG_TITLE,
        CONFIG_BODY.format(
            where=where, errors=_cut(" ; ".join(errors), 600), consequence=consequence
        ),
    )


def claude_down(monitor: Monitor, failures: int, cause: str) -> None:
    monitor.alert(
        "claude-down",
        "important",
        CLAUDE_DOWN_TITLE,
        CLAUDE_DOWN_BODY.format(failures=failures, cause=_first_line(cause)),
    )


def claude_budget(monitor: Monitor, month: str, spent: float, budget: float) -> None:
    monitor.alert(
        "claude-budget",
        "important",
        CLAUDE_BUDGET_TITLE,
        CLAUDE_BUDGET_BODY.format(month=month, spent=spent, budget=budget),
    )
