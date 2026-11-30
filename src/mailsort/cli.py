"""Interface en ligne de commande de mailsort."""

import csv
import errno
import json
import logging
import os
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from dotenv import find_dotenv, load_dotenv

from mailsort import __version__, gmail, jev
from mailsort.backup import DEFAULT_KEEP, BackupError, backup_database, list_backups
from mailsort.budget import month_key, month_name
from mailsort.claude import ClaudeAuthError, ClaudeClient, ClaudeError
from mailsort.clean import (
    CHARS_PER_TOKEN,
    attachment_names,
    bodies_from_message,
    clean_email_text,
    load_eml,
)
from mailsort.config import (
    FAMILIES,
    REPLY_LABEL_ID,
    SECONDARY_TYPE_QUESTION,
    TYPE_QUESTION,
    Config,
    ConfigError,
    Limits,
    load_config,
)
from mailsort.db import Database
from mailsort.dossiers import (
    FAILURES_STATE,
    ROLLBACK_STATE,
    DossierEvents,
    DossierWork,
    Rehearsal,
    corrections_fingerprint,
)
from mailsort.engine import NONE_OPTION
from mailsort.evaluate import (
    DEFAULT_PAIRS,
    CorrectionsAgreement,
    Evaluation,
    corrections_agreement,
    parse_pair,
)
from mailsort.labelsync import PARENT_KEY, LabelSyncError
from mailsort.learning import Knowledge, LearningData
from mailsort.monitor import (
    Monitor,
    claude_budget,
    claude_down,
    config_invalid,
    gmail_auth_lost,
    jev_auth_refused,
    jev_budget,
    jev_down,
    jev_hard_cap,
    quarantine,
    storage_failed,
)
from mailsort.prepare import MailSummary, summarize, summarize_message
from mailsort.runtime import AlreadyRunning, run_lock, setup_logging, stop_on_sigterm
from mailsort.senders import psl_version
from mailsort.sorter import (
    TOKENS_PER_MAIL_ESTIMATE,
    DryRun,
    DryRunReport,
    Row,
    Runner,
    RunReport,
    default_csv_path,
    mail_notes,
    note_title,
    notes_summary,
    preview_sync,
    reply_too_old,
    write_rows_csv,
)
from mailsort.versions import Learned, QuestionFingerprints, export_yaml

log = logging.getLogger("mailsort")

ConfigPath = Annotated[
    Path,
    typer.Option(
        "--config",
        envvar="MAILSORT_LABELS",
        help="Chemin de labels.yaml.",
        show_default=True,
    ),
]

app = typer.Typer(
    help="Tri automatique des e-mails Gmail par Jev.",
    no_args_is_help=True,
    add_completion=False,
)
labels_app = typer.Typer(help="Gestion des labels Gmail.", no_args_is_help=True)
app.add_typer(labels_app, name="labels")
db_app = typer.Typer(help="Base de données : sauvegarde.", no_args_is_help=True)
app.add_typer(db_app, name="db")
corrections_app = typer.Typer(help="Corrections manuelles : liste, quarantaine.")
app.add_typer(corrections_app, name="corrections")
learned_app = typer.Typer(
    help="Ce que le programme a appris de tes corrections.", no_args_is_help=True
)
app.add_typer(learned_app, name="learned")

# Codes de sortie d'un passage (spec v2.1, « Brancher mailsort à la surveillance du VPS ») :
# 0 réussi ; le gardien du VPS voit tout code non nul, même si l'alerte n'a pas pu partir.
EXIT_ACCESS = 1
"""Accès refusé, par Gmail ou par Jev."""
EXIT_INTERRUPTED = 2
"""Passage interrompu : arrêt demandé, Gmail indisponible ou quota du jour épuisé."""
EXIT_STORAGE = 3
"""Base illisible, disque plein ou sauvegarde impossible."""
EXIT_CONFIG = 4
"""Configuration inutilisable, sans configuration de secours."""

LAST_GOOD_CONFIG = "labels.last-good.yaml"
"""Copie de la dernière configuration valide, à côté de la base (v2.1)."""

JEV_DOWN_AFTER_PASSES = 3
QUARANTINE_STATE = "quarantine_alerts"
"""Alertes de quarantaine ouvertes : label → date d'envoi (fermées au bout de 7 jours)."""
QUARANTINE_ALERT_DAYS = 7
"""Passages d'affilée avec des échecs de Jev et aucun appel réussi avant l'alerte `jev-down`."""


def _fail(message: str, *, code: int = 1) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(code=code)


def _abort(message: str) -> None:
    """Erreur qui arrête un passage : écrite dans le journal (ligne ERROR) puis affichée."""
    log.error("%s", message)
    _fail(message)


def _db_path() -> Path:
    return Path(os.environ.get("MAILSORT_DB") or "mailsort.db")


def _interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _confirm_cost(to_ask: int, yes: bool) -> None:
    """Au-delà de CONFIRM_ABOVE mails à envoyer à Jev, demande confirmation (si quelqu'un est
    là pour répondre : lancé par le cron, le passage continue)."""
    if to_ask > CONFIRM_ABOVE and not yes and _interactive():
        typer.confirm("Continuer ?", abort=True)


@contextmanager
def _progress(length: int, label: str) -> Iterator[Callable[[], None]]:
    """Barre de progression dans un terminal ; rien quand le passage tourne sans terminal."""
    if not _interactive() or length == 0:
        yield lambda: None
        return
    with typer.progressbar(length=length, label=label, file=sys.stderr) as bar:

        def advance() -> None:
            bar.update(1)

        advance.bar = bar  # type: ignore[attr-defined]  (longueur corrigée en route)
        yield advance


def _jev_client(monitor: Monitor | None = None) -> jev.JevClient:
    try:
        return jev.JevClient.from_env()
    except jev.JevError as exc:
        if monitor is not None and isinstance(exc, jev.JevAuthError):
            jev_auth_refused(monitor, str(exc))
        _abort(str(exc))
        raise  # pour le typage : _abort lève toujours


def _claude_client() -> ClaudeClient | None:
    """Client Claude des dossiers (spec v2) ; None sans ANTHROPIC_API_KEY : les dossiers
    attendent dans la file, le tri n'en dépend pas."""
    try:
        return ClaudeClient.from_env()
    except ClaudeAuthError:
        return None


def learned_yaml_path() -> Path:
    """`labels.learned.yaml`, à côté de la base (dossier de données du VPS)."""
    return _db_path().with_name("labels.learned.yaml")


def _note_state(key: str, value: dict[str, object]) -> None:
    """Garde un état en base pour `mailsort status`, sans jamais faire échouer la commande."""
    try:
        with Database.open(_db_path()) as db, db.transaction():
            db.set_state(key, json.dumps(value, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 — simple information pour `status`
        log.warning("État « %s » non enregistré : %s", key, exc)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _load_config(path: Path) -> Config:
    try:
        return load_config(path)
    except ConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc


def _user_addresses() -> list[str]:
    raw = os.environ.get("MAILSORT_USER_EMAILS", "")
    return [address.strip() for address in raw.split(",") if address.strip()]


EmlPath = Annotated[
    Path,
    typer.Argument(
        exists=True,
        dir_okay=False,
        help="Fichier .eml (dans Gmail : ⋮ → « Télécharger le message »).",
    ),
]


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"mailsort {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Affiche la version."
        ),
    ] = False,
) -> None:
    """Tri automatique des e-mails Gmail par Jev."""
    # Les variables déjà définies dans l'environnement ne sont pas écrasées.
    load_dotenv(find_dotenv(usecwd=True))


@app.command()
def auth() -> None:
    """Connexion à Gmail dans le navigateur ; crée ou remplace token.json (à lancer sur le Mac)."""
    secret, token = gmail.client_secret_path(), gmail.token_path()
    typer.echo("Ouverture du navigateur pour autoriser l'accès à Gmail…")
    try:
        gmail.run_auth_flow(secret, token)
        email = gmail.Gmail.connect(token).profile_email()
    except gmail.GmailError as exc:
        _fail(str(exc))
    typer.echo(f"Accès autorisé pour {email}. Jeton écrit dans {token} (droits 600).")
    typer.echo("Sur le VPS : copier ce fichier à côté de .env (scp), sans le commiter.")


def _connect_gmail(
    *, authorize_if_missing: bool = False, monitor: Monitor | None = None
) -> gmail.Gmail:
    """Connexion à Gmail. Avec `authorize_if_missing`, ouvre le navigateur pour l'autorisation
    si aucun jeton n'existe encore (usage local, sur le Mac, jamais sans terminal). Un accès
    refusé est signalé à la surveillance du VPS quand `monitor` est donné."""
    token = gmail.token_path()
    try:
        if authorize_if_missing and not token.exists() and _interactive():
            typer.echo("Aucun jeton Gmail : ouverture du navigateur pour autoriser l'accès…")
            gmail.run_auth_flow(gmail.client_secret_path(), token)
        elif (
            authorize_if_missing and not token.exists() and not gmail.client_secret_path().exists()
        ):
            gmail.run_auth_flow(gmail.client_secret_path(), token)  # message explicite
        return gmail.Gmail.connect(token)
    except gmail.GmailError as exc:
        if monitor is not None and isinstance(exc, gmail.GmailAuthError):
            gmail_auth_lost(monitor, str(exc))
            _note_state("gmail_access", {"ok": False, "at": _now_iso(), "error": str(exc)})
        _abort(str(exc))
        raise  # pour le typage : _abort lève toujours


@app.command()
def messages(
    query: Annotated[
        str, typer.Option("--query", "-q", help="Recherche Gmail, comme dans la barre de Gmail.")
    ] = gmail.DEFAULT_QUERY,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Nombre de mails.")] = 10,
) -> None:
    """Liste les derniers mails (identifiant, date, expéditeur, objet), en lecture seule."""
    box = _connect_gmail()
    try:
        for message_id, _ in box.list_messages(query, limit):
            headers = box.get_headers(message_id, ["From", "Subject", "Date"])
            sender = str(headers.get("From") or "")[:30]
            subject = str(headers.get("Subject") or "")[:60]
            date = str(headers.get("Date") or "")[:16]
            typer.echo(f"{message_id}  {date:<16}  {sender:<30}  {subject}")
    except gmail.GmailError as exc:
        _fail(str(exc))


CONFIRM_ABOVE = 500
"""Au-delà de ce nombre de mails à envoyer à Jev, le passage demande confirmation."""
DRY_RUN_DEFAULT_LIMIT = 200


@app.command()
def run(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Passage à blanc : classe sans rien modifier dans Gmail, affiche le bilan "
            "et écrit un CSV.",
        ),
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            help="Nombre de mails, du plus récent au plus ancien (passage à blanc : 200 par "
            "défaut ; vrai passage : toute la boîte par défaut).",
        ),
    ] = None,
    all_: Annotated[bool, typer.Option("--all", help="Toute la boîte (ignore --limit).")] = False,
    query: Annotated[
        str, typer.Option("--query", "-q", help="Recherche Gmail pour restreindre les mails.")
    ] = gmail.DEFAULT_QUERY,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Ne pas demander confirmation.")] = False,
    review: Annotated[
        bool,
        typer.Option(
            "--review/--no-review",
            help="Passage à blanc : lister les mails 🤔 To Review avec leurs scores et la raison.",
        ),
    ] = True,
    report_csv: Annotated[
        bool,
        typer.Option(
            "--csv",
            help="Vrai passage : écrire un CSV des mails modifiés (labels ajoutés, retirés).",
        ),
    ] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Passage de tri : nouveaux mails, labels modifiés et corrections manuelles."""
    if dry_run:
        cfg = _load_config(config)
        _dry_run(cfg, query, None if all_ else (limit or DRY_RUN_DEFAULT_LIMIT), yes, review)
        return
    _real_run(config, query, None if all_ else limit, yes, force=False, report_csv=report_csv)


def _catch_up_senders(classifier: DryRun) -> None:
    """Rattrapage unique des expéditeurs (spec v2), annoncé : sans cela, le passage semble
    bloqué pendant que le programme relit l'en-tête `From` des mails déjà triés."""
    pending = len(classifier.db.messages_without_sender())
    if not pending:
        return
    typer.echo(
        f"Rattrapage des expéditeurs : {pending} mail(s) à relire dans Gmail (une seule fois, "
        f"environ {max(1, round(pending * 0.12 / 60))} min)…"
    )
    with _progress(pending, "Expéditeurs") as advance:
        classifier.catch_up_senders(advance)


def _dry_run(cfg: Config, query: str, limit: int | None, yes: bool, review: bool) -> None:
    box = _connect_gmail(authorize_if_missing=True)
    client = _jev_client()
    db_path = _db_path()
    try:
        with run_lock(db_path), client, Database.open(db_path) as db:
            try:
                dry = DryRun(box, client, db, cfg, user_addresses=_user_addresses())
                typer.echo("Passage à blanc : rien n'est modifié dans Gmail.")
                _catch_up_senders(dry)
                typer.echo("Liste des mails…")
                messages = dry.list_messages(query, limit)
                to_ask = dry.uncached_count(messages)
                estimate = jev.cost_usd(to_ask * TOKENS_PER_MAIL_ESTIMATE)
                typer.echo(
                    f"{len(messages)} mails à classer, dont {to_ask} à envoyer à Jev "
                    f"(coût estimé ≈ {estimate:.2f} $)."
                )
                _confirm_cost(to_ask, yes)
                with _progress(len(messages), "Classement") as advance:
                    report = dry.run(messages, progress=advance)
                typer.echo(
                    "Aperçu de la synchronisation (rien n'est écrit) : un vrai passage rejoué sur"
                    " une copie de la base, une à quelques minutes…"
                )
                sync = preview_sync(
                    box, client, db, cfg, query, limit, user_addresses=_user_addresses()
                )
            except (gmail.GmailError, jev.JevError) as exc:
                _fail(str(exc))
    except AlreadyRunning as exc:
        _fail(str(exc))

    csv_path = default_csv_path()
    dry.write_csv(csv_path)
    if review:
        _print_review_list(cfg, dry.rows)
    _print_dry_run(cfg, report)
    _print_notes_summary(cfg, dry.rows)
    typer.echo(f"\nDétail par mail : {csv_path}")
    _print_sync_preview(cfg, sync, box, csv_path.with_name(f"sync-{csv_path.name}"))


def _print_sync_preview(cfg: Config, report: RunReport, box: gmail.Gmail, path: Path) -> None:
    """Ce que le vrai passage ferait de la synchronisation, et le détail des corrections."""
    names = {label.id: label.name for label in cfg.labels}
    sync = report.sync
    typer.echo("\nSynchronisation : ce que le vrai passage ferait")
    if sync is not None:
        if sync.created:
            typer.echo(f"  Labels à créer : {', '.join(sync.created)}")
        for old, new in sync.renamed:
            typer.echo(f"  Label à renommer : {old} → {new}")
        for label_id in sync.recreated:
            typer.echo(
                f"  Label supprimé dans Gmail, à recréer et reposer sur "
                f"{report.reposted.get(label_id, 0)} mail(s) : {names.get(label_id, label_id)}"
            )
    typer.echo(f"  Écritures interrompues à remettre d'accord : {report.reconciled}")
    added = sum(1 for _, _, action in report.corrections if action == "added")
    typer.echo(
        f"  Corrections repérées : {len(report.corrections)} ({added} ajout(s), "
        f"{len(report.corrections) - added} retrait(s))"
    )
    typer.echo(f"  Gestes annulés : {len(report.cancelled)}")
    typer.echo(f"  ✉️ To Reply à retirer, tu as répondu : {report.answered}")
    typer.echo(f"  Mails de tes adresses, jamais triés : {report.own}")
    typer.echo(
        f"  Mails que le passage modifierait : {report.changed} "
        f"(+{sum(report.added.values())} / -{sum(report.removed.values())} labels)"
    )
    for reason, count in sorted(report.deferred.items()):
        typer.echo(f"  Laissés pour plus tard ({reason}) : {count}")
    if not report.corrections and not report.cancelled:
        return
    rows = []
    for message_id, label_id, action in report.corrections:
        rows.append((message_id, label_id, "ajouté" if action == "added" else "retiré"))
    for message_id, label_id in report.cancelled:
        rows.append((message_id, label_id, "geste annulé"))
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["message_id", "date", "from", "subject", "label", "geste"])
        for index, (message_id, label_id, gesture) in enumerate(rows):
            try:
                headers = box.get_headers(message_id, ["From", "Subject", "Date"])
            except gmail.GmailError:
                headers = None
            values = [
                str(headers.get(h) or "") if headers else "" for h in ("Date", "From", "Subject")
            ]
            writer.writerow([message_id, *values, names.get(label_id, label_id), gesture])
            if index < 30:
                typer.echo(
                    f"    {gesture:<12} {names.get(label_id, label_id):<26} "
                    f"{values[1][:28]:<28} {values[2][:50]}"
                )
    if len(rows) > 30:
        typer.echo(f"    … et {len(rows) - 30} autre(s)")
    typer.echo(f"  Détail des corrections : {path}")


OPEN_ALERTS_STATE = "monitor_open"
"""Alertes envoyées par un passage et pas encore résolues (pour ne résoudre que celles-là)."""


def _open_alerts(db: Database) -> set[str]:
    return set(json.loads(db.get_state(OPEN_ALERTS_STATE) or "[]"))


def _mark_alert_open(key: str) -> None:
    """Note une alerte envoyée hors d'un passage (base pas encore ouverte)."""
    try:
        with Database.open(_db_path()) as db, db.transaction():
            db.set_state(OPEN_ALERTS_STATE, json.dumps(sorted(_open_alerts(db) | {key})))
    except Exception as exc:  # noqa: BLE001 — la surveillance ne fait jamais échouer
        log.warning("Alerte « %s » non notée en base : %s", key, exc)


def _run_config(path: Path, monitor: Monitor) -> tuple[Config, bool]:
    """Configuration d'un vrai passage. Chaque chargement réussi en garde une copie à côté de la
    base ; si le fichier ne se charge plus, le passage repart de cette copie (si elle reste
    valide pour cette version du programme), avec l'alerte `config`. Sans copie utilisable,
    le passage s'arrête avec le code 4. Renvoie la configuration, et vrai si c'est la copie."""
    last_good = _db_path().parent / LAST_GOOD_CONFIG
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        log.error("%s", exc)
        typer.echo(str(exc), err=True)
        try:
            cfg = load_config(last_good)
        except ConfigError:
            config_invalid(monitor, str(path), exc.errors, fallback=False)
            _mark_alert_open("config")
            log.error(
                "Aucune configuration de secours utilisable (%s) : passage arrêté.", last_good
            )
            _fail(
                f"Aucune configuration de secours utilisable ({last_good}) : passage arrêté.",
                code=EXIT_CONFIG,
            )
            raise
        config_invalid(monitor, str(path), exc.errors, fallback=True)
        log.warning("Passage avec la dernière configuration valide (%s).", last_good)
        typer.echo(f"Passage avec la dernière configuration valide ({last_good}).", err=True)
        return cfg, True
    try:
        text = path.read_text(encoding="utf-8")
        if not last_good.exists() or last_good.read_text(encoding="utf-8") != text:
            last_good.parent.mkdir(parents=True, exist_ok=True)
            tmp = last_good.with_name(f".{last_good.name}.tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, last_good)
    except OSError as exc:
        log.warning("Copie de la configuration valide impossible : %s", exc)
    return cfg, False


def _real_run(
    config_path: Path,
    query: str,
    limit: int | None,
    yes: bool,
    *,
    force: bool,
    report_csv: bool,
) -> None:
    """Vrai passage (ou retri forcé) : verrou, journal, labels posés dans Gmail, bilan.

    Surveillance du VPS : les erreurs sont signalées par le dossier de dépôt, et chaque échec
    se termine par un code de sortie non nul (1 accès refusé, 2 interrompu, 3 stockage,
    4 configuration). Un vrai passage réussi (pas un retri forcé) envoie son battement."""
    setup_logging()
    mode = "resort" if force else "run"
    db_path = _db_path()
    monitor = Monitor.from_env()
    started = time.monotonic()
    cfg, fallback = _run_config(config_path, monitor)
    try:
        with run_lock(db_path), stop_on_sigterm():
            log.info("Début du passage (%s, requête « %s », limite %s)", mode, query, limit)
            box = _connect_gmail(authorize_if_missing=True, monitor=monitor)
            client = _jev_client(monitor)
            with client, Database.open(db_path) as db:
                report = _run_passage(
                    box, client, db, cfg, query, limit, yes, force, report_csv, monitor=monitor
                )
                _after_run(db, cfg, report, monitor, config_fallback=fallback)
    except AlreadyRunning as exc:
        log.warning("%s", exc)
        _fail(str(exc), code=EXIT_INTERRUPTED)
    except (typer.Exit, typer.Abort):
        raise
    except KeyboardInterrupt:
        log.warning("Passage interrompu avant le tri.")
        _fail("Passage interrompu.", code=EXIT_INTERRUPTED)
    except (sqlite3.DatabaseError, BackupError) as exc:
        _storage_error(monitor, exc)
    except OSError as exc:
        if exc.errno != errno.ENOSPC:
            log.exception("Erreur inattendue : passage arrêté")
            raise
        _storage_error(monitor, exc)
    except Exception:
        log.exception("Erreur inattendue : passage arrêté")
        raise
    if report.stopped:
        raise typer.Exit(code=EXIT_INTERRUPTED)
    if not force and monitor.enabled:
        monitor.resolve("storage")
        monitor.heartbeat(time.monotonic() - started)


def _after_run(
    db: Database,
    cfg: Config,
    report: RunReport,
    monitor: Monitor,
    *,
    config_fallback: bool = False,
) -> None:
    """Après un passage : état pour `mailsort status`, configuration, Jev en panne, budgets du
    mois. Une alerte n'est résolue que si un passage l'avait envoyée."""
    opened = _open_alerts(db)

    def raise_alert(key: str, send: Callable[[], None]) -> None:
        send()
        opened.add(key)

    def resolve(key: str) -> None:
        if key in opened:
            monitor.resolve(key)
            opened.discard(key)

    if config_fallback:
        opened.add("config")  # alerte déjà envoyée au chargement
    else:
        resolve("config")

    passes = int(db.get_state("jev_failed_passes") or 0)
    if report.jev_mails:
        passes = 0
        resolve("jev-down")
    elif report.jev_failures:
        passes += 1
    if passes >= JEV_DOWN_AFTER_PASSES:
        cause = report.errors[-1][1] if report.errors else "aucune réponse"
        log.error("Jev n'a répondu à aucun appel depuis %d passages.", passes)
        raise_alert("jev-down", lambda: jev_down(monitor, passes, cause))

    spend = report.spend
    if spend is not None:
        limits = cfg.limits
        month = month_name(spend.month)
        log.info("Dépense du mois (%s) : %s", month, spend.describe(limits))
        cap = limits.jev_monthly_budget_usd * limits.new_mails_hard_cap_multiplier
        if spend.hard_cap_reached(limits):
            log.error("Plafond de sécurité Jev atteint : %.2f $ sur %g $.", spend.jev, cap)
            raise_alert("jev-hard-cap", lambda: jev_hard_cap(monitor, month, spend.jev, cap))
        else:
            resolve("jev-hard-cap")
        if spend.budget_reached(limits):
            log.warning(
                "Budget Jev du mois atteint : travail de fond arrêté jusqu'au mois suivant."
            )
            raise_alert(
                "jev-budget",
                lambda: jev_budget(monitor, month, spend.jev, limits.jev_monthly_budget_usd),
            )
        else:
            resolve("jev-budget")

    # Dossiers Claude (spec v2) : Claude en panne, budget du mois.
    failures = int(db.get_state(FAILURES_STATE) or 0)
    events = report.dossiers
    if failures >= cfg.claude.down_after_failures:
        cause = (events.auth_error if events else None) or "appels en échec"
        raise_alert("claude-down", lambda: claude_down(monitor, failures, cause))
    elif failures == 0:
        resolve("claude-down")
    if events is not None and events.budget_blocked and spend is not None:
        raise_alert(
            "claude-budget",
            lambda: claude_budget(
                monitor,
                month_name(spend.month),
                spend.claude,
                cfg.limits.claude_monthly_budget_usd,
            ),
        )
    elif spend is not None and spend.claude < cfg.limits.claude_monthly_budget_usd:
        resolve("claude-budget")

    # Quarantaine (v2.1, correction 10) : alerte à l'ouverture, fermée à la libération ou au
    # bout de 7 jours (la quarantaine, elle, reste).
    quarantines = json.loads(db.get_state(QUARANTINE_STATE) or "{}")
    for label_id, count in sorted(report.quarantined.items()):
        label = cfg.by_id.get(label_id)
        name = label.name if label else label_id
        raise_alert(
            f"quarantine:{label_id}",
            lambda label_id=label_id, name=name, count=count: quarantine(
                monitor, label_id, name, count
            ),
        )
        quarantines[label_id] = _now_iso()
    remaining = db.quarantined_counts()
    for label_id, since in sorted(quarantines.items()):
        age = datetime.now().astimezone() - datetime.fromisoformat(since)
        if label_id not in remaining or age.days >= QUARANTINE_ALERT_DAYS:
            resolve(f"quarantine:{label_id}")
            del quarantines[label_id]

    with db.transaction():
        db.set_state(QUARANTINE_STATE, json.dumps(quarantines))
        db.set_state("gmail_access", json.dumps({"ok": True, "at": _now_iso()}))
        db.set_state("jev_failed_passes", str(passes))
        db.set_state(OPEN_ALERTS_STATE, json.dumps(sorted(opened)))


def _storage_error(monitor: Monitor, exc: Exception) -> None:
    """Base illisible, disque plein ou sauvegarde impossible : signalé à la surveillance,
    passage arrêté (code 3)."""
    log.exception("Base illisible ou disque plein : passage arrêté")
    storage_failed(monitor, str(exc))
    _fail(f"Base illisible ou disque plein : {exc}", code=EXIT_STORAGE)


def _run_passage(
    box: gmail.Gmail,
    client: jev.JevClient,
    db: Database,
    cfg: Config,
    query: str,
    limit: int | None,
    yes: bool,
    force: bool,
    report_csv: bool,
    *,
    monitor: Monitor | None = None,
) -> RunReport:
    mode = "resort" if force else "run"
    with db.transaction():
        run_id = db.start_run(mode)
    runner = Runner(
        box,
        client,
        db,
        cfg,
        user_addresses=_user_addresses(),
        force=force,
        keep_rows=report_csv,
        claude=_claude_client(),
    )
    try:
        typer.echo("Synchronisation des labels et photo de Gmail…")
        messages = runner.prepare(query, limit)
        _print_sync(runner.report)
        to_ask = runner.uncached_count(messages, force=force)
        estimate = jev.cost_usd(to_ask * TOKENS_PER_MAIL_ESTIMATE)
        typer.echo(
            f"{len(messages)} mails dans le périmètre, dont {to_ask} à envoyer à Jev "
            f"(coût estimé ≈ {estimate:.2f} $)."
        )
        _confirm_cost(to_ask, yes)
        with _progress(len(messages), "Tri") as advance:
            report = runner.run(messages, progress=advance)
    except typer.Abort:
        with db.transaction():
            db.finish_run(run_id, {}, "annulé avant le tri")
        raise
    except KeyboardInterrupt:
        with db.transaction():
            db.finish_run(run_id, runner.report.as_stats(), "interrompu")
        log.warning("Passage interrompu : le suivant reprendra là où il s'est arrêté.")
        _fail(
            "Passage interrompu : le suivant reprendra là où il s'est arrêté.",
            code=EXIT_INTERRUPTED,
        )
        raise
    except (gmail.GmailError, jev.JevError) as exc:
        with db.transaction():
            db.finish_run(run_id, runner.report.as_stats(), str(exc))
        code = EXIT_INTERRUPTED
        if isinstance(exc, gmail.GmailAuthError):
            code = EXIT_ACCESS
            if monitor is not None:
                gmail_auth_lost(monitor, str(exc))
            with db.transaction():
                db.set_state(
                    "gmail_access",
                    json.dumps({"ok": False, "at": _now_iso(), "error": str(exc)}),
                )
        elif isinstance(exc, jev.JevAuthError):
            code = EXIT_ACCESS
            if monitor is not None:
                jev_auth_refused(monitor, str(exc))
        log.error("%s", _stop_message(exc))
        _fail(_stop_message(exc), code=code)
        raise

    with db.transaction():
        db.finish_run(run_id, report.as_stats(), report.stopped)
    try:
        if export_yaml(db, cfg, learned_yaml_path()):
            log.info("labels.learned.yaml régénéré.")
    except OSError as exc:
        log.warning("labels.learned.yaml non écrit : %s", exc)
    _log_report(cfg, report, box)
    _print_run(cfg, report)
    if report_csv:
        path = Path(f"{mode}-{datetime.now():%Y%m%d-%H%M%S}.csv")
        try:
            write_rows_csv(cfg, runner.rows(), path, changes=True)
            typer.echo(f"\nMails modifiés : {path}")
        except gmail.GmailError as exc:
            typer.echo(f"CSV non écrit : {exc}", err=True)
    return report


def _stop_message(exc: Exception) -> str:
    if isinstance(exc, LabelSyncError):
        return f"Synchronisation des labels impossible : {exc}"
    if isinstance(exc, jev.JevAuthError):
        return f"Accès Jev refusé : {exc}"
    return str(exc)


def _print_sync(report: RunReport) -> None:
    sync = report.sync
    if sync is None:
        return
    for name in sync.created:
        typer.echo(f"  Label créé : {name}")
    for old, new in sync.renamed:
        typer.echo(f"  Label renommé : {old} → {new}")
    for label_id in sync.recreated:
        count = report.reposted.get(label_id, 0)
        typer.echo(
            f"  Label supprimé dans Gmail, recréé et reposé sur {count} mail(s) : {label_id}"
        )
    if report.reconciled:
        typer.echo(
            f"  {report.reconciled} mail(s) d'un passage interrompu remis d'accord avec Gmail."
        )
    for note in sync.color_notes:
        typer.echo(f"  {note}")
    for label_id in sync.orphans:
        typer.echo(
            f"  Label « {label_id} » retiré de labels.yaml mais gardé dans Gmail "
            f"(`mailsort labels delete {label_id} --confirm` pour le supprimer)."
        )


def _log_report(cfg: Config, report: RunReport, box: gmail.Gmail) -> None:
    names = {label.id: label.name for label in cfg.labels}

    def fmt(counter: Counter[str]) -> str:
        return ", ".join(f"{names.get(k, k)} {v}" for k, v in sorted(counter.items())) or "aucun"

    log.info(
        "Bilan : %d mails dans le périmètre, %d triés (%d nouveaux), %d ignorés, %d modifiés, "
        "%d corrections manuelles, %d erreurs, %d 🤔 To Review",
        report.listed,
        report.total,
        report.new,
        report.skipped,
        report.changed,
        len(report.corrections),
        len(report.errors),
        report.label_counts.get("to_review", 0),
    )
    log.info(
        "Gestes : %d geste(s) annulé(s), %d ✉️ To Reply retiré(s) après réponse ; "
        "%d mail(s) de tes adresses non triés ; %s mail(s) mis à la corbeille depuis le "
        "passage précédent",
        len(report.cancelled),
        report.answered,
        report.own,
        "?" if report.trashed is None else report.trashed,
    )
    log.info(
        "Apprentissage : %d suppression(s) apprise(s) pour 🗑️ Deletable, %d restaurée(s), "
        "%d ignorée(s) ; %d seuil(s) appris (%d modifié(s) pendant ce passage) ; "
        "quarantaine : %s",
        report.deletions,
        report.restored,
        sum(report.deletions_ignored.values()),
        report.learned_total,
        len(report.learned_changes),
        fmt(Counter(report.quarantined)),
    )
    for line in dossier_lines(cfg, report.dossiers):
        log.info("Dossiers Claude : %s", line)
    log.info("Labels ajoutés : %s", fmt(report.added))
    log.info("Labels retirés : %s", fmt(report.removed))
    log.info("Labels présents : %s", fmt(report.label_counts))
    log.info("Doutes (label non posé) : %s", fmt(report.doubts))
    log.info(
        "Jev : %d appel(s), %d tokens, %.4f $ ; Gmail : %d nouvelle(s) tentative(s), %.0f s "
        "d'attente pour le quota",
        report.jev_calls,
        report.input_tokens,
        jev.cost_usd(report.input_tokens),
        box.retries,
        box.limiter.waited,
    )
    if report.stopped:
        log.error("Passage arrêté avant la fin : %s", report.stopped)


def dossier_lines(cfg: Config, events: DossierEvents | None) -> list[str]:
    """Ce qui s'est passé pour les dossiers Claude pendant le passage."""
    if events is None:
        return []

    def name(label_id: str) -> str:
        label = cfg.by_id.get(label_id)
        return label.name if label else label_id

    lines = [f"dossier Claude en attente pour {name(i)}" for i in events.queued]
    lines += [f"Claude appelé pour {name(i)}" for i in events.called]
    lines += [f"proposition pour {name(i)} en vérification" for i in events.verifying]
    lines += [f"proposition de Claude appliquée à {name(i)}" for i in events.applied]
    lines += [f"proposition pour {name(i)} refusée ({why})" for i, why in events.refused]
    lines += [f"réponse de Claude pour {name(i)} rejetée ({why})" for i, why in events.rejected]
    if events.failures:
        lines.append(f"{events.failures} appel(s) à Claude en échec")
    if events.budget_blocked:
        lines.append("budget Claude du mois atteint")
    return lines


def _print_run(cfg: Config, report: RunReport) -> None:
    total = report.total

    def share(count: int) -> str:
        return f"{100 * count / total:5.1f} %" if total else "    –"

    typer.echo("")
    # « vérifiés » : un mail repris de la base n'est pas « trié » de nouveau (spec v2).
    details = [
        f"{total} mails vérifiés",
        f"{report.asked} envoyé{'s' if report.asked > 1 else ''} à Jev",
        f"{report.changed} modifié{'s' if report.changed > 1 else ''}",
    ]
    if report.new:
        details.append(f"{report.new} nouveau{'x' if report.new > 1 else ''}")
    if report.skipped:
        details.append(f"{report.skipped} ignorés")
    if report.corrections:
        details.append(f"{len(report.corrections)} corrections manuelles")
    if report.cancelled:
        details.append(f"{len(report.cancelled)} gestes annulés")
    if report.answered:
        details.append(f"{report.answered} ✉️ To Reply répondus")
    if report.own:
        details.append(f"{report.own} de tes adresses, non triés")
    if report.errors:
        details.append(f"{len(report.errors)} en erreur")
    deferred = sum(report.deferred.values())
    if deferred:
        details.append(f"{deferred} laissés pour plus tard")
    typer.echo(" · ".join(details))
    learned = []
    if report.deletions:
        learned.append(f"{report.deletions} suppression(s) apprise(s) pour 🗑️ Deletable")
    if report.restored:
        learned.append(f"{report.restored} restaurée(s)")
    if report.learned_changes:
        mails = sum(report.learned_mails.values())
        learned.append(
            f"{len(report.learned_changes)} seuil(s) appris modifié(s), {mails} mail(s) changé(s)"
        )
    for label_id, count in sorted(report.quarantined.items()):
        label = cfg.by_id.get(label_id)
        learned.append(
            f"{count} corrections sur {label.name if label else label_id} en quarantaine "
            "(`mailsort corrections release` pour les libérer)"
        )
    learned += dossier_lines(cfg, report.dossiers)
    for line in report.upgrade:
        typer.echo(f"Nouvelle version : {line}")
    if learned:
        typer.echo("Apprentissage : " + " · ".join(learned))
    typer.echo(
        f"Jev : {report.jev_calls} appel(s) · {report.input_tokens} tokens · "
        f"{jev.cost_usd(report.input_tokens):.4f} $"
    )
    if report.spend is not None:
        typer.echo(
            f"Dépense de {month_name(report.spend.month)} : {report.spend.describe(cfg.limits)}"
        )
    reasons = {
        "per_pass": "plafond du passage atteint",
        "budget": "budget Jev du mois atteint (travail de fond)",
        "hard_cap": "plafond de sécurité Jev atteint (nouveaux mails)",
        "jev_down": "Jev ne répond plus",
    }
    for reason, count in sorted(report.deferred.items()):
        typer.echo(f"{count} mail(s) laissé(s) pour plus tard : {reasons.get(reason, reason)}.")
    typer.echo(f"\n  {'Label':<28} {'présents':>8}  {'part':>7}  {'ajoutés':>7}  {'retirés':>7}")
    families = ["type", "domain", "action", "cleanup", "system"]
    for family in families:
        for label in cfg.labels:
            if label.family != family or not label.enabled:
                continue
            count = report.label_counts[label.id]
            typer.echo(
                f"  {label.name:<28} {count:>8}  {share(count)}  "
                f"{report.added[label.id]:>7}  {report.removed[label.id]:>7}"
            )
    typer.echo(f"\n  {'Aucun label':<28} {report.no_label:>8}  {share(report.no_label)}")
    typer.echo(
        f"  {'Seulement 🤔 To Review':<28} {report.review_only:>8}  {share(report.review_only)}"
    )
    if report.doubts:
        names = {label.id: label.name for label in cfg.labels}
        doubts = ", ".join(
            f"{'type incertain' if k == 'type' else names.get(k, k)} {v}"
            for k, v in report.doubts.most_common()
        )
        typer.echo(f"Doutes (label non posé) : {doubts}")
    for message_id, error in report.errors[:5]:
        typer.echo(f"Erreur sur {message_id} : {error}", err=True)
    if len(report.errors) > 5:
        typer.echo(f"… et {len(report.errors) - 5} autre(s) erreur(s).", err=True)
    if report.errors:
        typer.echo("Les mails en erreur seront repris au prochain passage.", err=True)
    if report.stopped:
        typer.echo(f"Passage arrêté avant la fin : {report.stopped}", err=True)


def _print_review_list(cfg: Config, rows: list[Row]) -> None:
    """Un bloc par mail 🤔 To Review (sans repère), avec ses doutes ; les mails aux doutes
    semblables se suivent."""
    rank = {count.key: i for i, count in enumerate(notes_summary(cfg, rows))}
    entries = [(row, mail_notes(cfg, row)) for row in rows if row.in_review]
    if not entries:
        return
    entries.sort(key=lambda e: (sorted(rank[c.key] for c in e[1]), e[0].date))
    order = list(cfg.by_id)
    typer.echo(f"\nMails 🤔 To Review ({len(entries)})")
    for row, notes in entries:
        sender = row.sender if len(row.sender) <= 40 else row.sender[:39] + "…"
        typer.echo(f"\n  {row.message_id}  {row.short_date}  {sender}")
        typer.echo(f"    Objet  : {row.subject or '(sans objet)'}")
        others = [i for i in sorted(row.decision.labels, key=order.index) if i != "to_review"]
        names = ", ".join(cfg.by_id[i].name for i in others) or "aucun autre label"
        typer.echo(f"    Labels : {names}")
        for note in notes:
            typer.echo(f"    • {note.detail}")


def _print_dry_run(cfg: Config, report: DryRunReport) -> None:
    total = report.total

    def share(count: int) -> str:
        return f"{100 * count / total:5.1f} %" if total else "    –"

    typer.echo("")
    details = [f"{total} mails classés"]
    if report.skipped:
        details.append(f"{report.skipped} ignorés (envoyés, brouillons)")
    if report.own:
        details.append(f"{report.own} de tes adresses, non triés")
    if report.errors:
        details.append(f"{len(report.errors)} en erreur")
    typer.echo(" · ".join(details))
    typer.echo(
        f"Jev : {report.jev_calls} appel(s) · {report.input_tokens} tokens · "
        f"{jev.cost_usd(report.input_tokens):.4f} $ · {report.cached} mail(s) repris "
        "des réponses déjà enregistrées"
    )

    families = [
        ("Types", "type"),
        ("Domaines", "domain"),
        ("Actions", "action"),
        ("Nettoyage", "cleanup"),
        ("Technique", "system"),
    ]
    for title, family in families:
        labels = [lb for lb in cfg.labels if lb.family == family and lb.enabled]
        if not labels:
            continue
        typer.echo(f"\n{title}")
        for label in labels:
            count = report.label_counts[label.id]
            typer.echo(f"  {label.name:<28} {count:>6}  {share(count)}")

    typer.echo("")
    typer.echo(f"  {'Aucun label':<28} {report.no_label:>6}  {share(report.no_label)}")
    typer.echo(
        f"  {'Seulement 🤔 To Review':<28} {report.review_only:>6}  {share(report.review_only)}"
    )
    typer.echo(f"  {'Total trié':<28} {total:>6}")
    typer.echo("Un mail peut avoir plusieurs labels : la somme des lignes dépasse le total.")
    if report.learned_mails:
        names = {label.id: label.name for label in cfg.labels}
        changes = ", ".join(
            f"{key[0]}{names.get(key[1:], key[1:])} {count}"
            for key, count in sorted(report.learned.items(), key=lambda kv: (kv[0][1:], kv[0]))
        )
        typer.echo(
            f"\nApprentissage : {report.learned_mails} mail(s) aux labels différents de ceux des"
            f" seuils par défaut ({changes}). Détail : colonne « learned » du CSV."
        )
    else:
        typer.echo("\nApprentissage : aucun mail ne change par rapport aux seuils par défaut.")
    for message_id, error in report.errors[:5]:
        typer.echo(f"Erreur sur {message_id} : {error}", err=True)
    if len(report.errors) > 5:
        typer.echo(f"… et {len(report.errors) - 5} autre(s) erreur(s).", err=True)
    if report.stopped:
        typer.echo(f"Passage arrêté avant la fin : {report.stopped}", err=True)


def _print_notes_summary(cfg: Config, rows: list[Row]) -> None:
    summary = notes_summary(cfg, rows)
    if not summary:
        return
    typer.echo("\nDoutes et absence de repère                           mails  dont To Review")
    for count in summary:
        typer.echo(f"  {note_title(cfg, count.key):<51} {count.mails:>5}  {count.in_review:>8}")
    typer.echo(
        "Un doute laisse seulement le label non posé ; seule l'absence de repère envoie en "
        "🤔 To Review."
    )


@app.command()
def resort(
    all_: Annotated[
        bool, typer.Option("--all", help="Repose toutes les questions sur tous les mails.")
    ] = False,
    query: Annotated[
        str, typer.Option("--query", "-q", help="Recherche Gmail pour restreindre les mails.")
    ] = gmail.DEFAULT_QUERY,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Ne pas demander confirmation.")] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Retri complet forcé : repose toutes les questions à Jev, puis met Gmail à jour.
    Les corrections manuelles (verrous) sont respectées."""
    if not all_:
        _fail(
            "Ajouter --all pour confirmer : toutes les questions seront reposées à Jev sur tous "
            "les mails (coût affiché avant de commencer)."
        )
    _real_run(config, query, None, yes, force=True, report_csv=False)


@app.command("eval")
def eval_(
    compare: Annotated[
        list[str] | None,
        typer.Option(
            "--compare",
            "-c",
            help="Paire « Nom du label Gmail=id_du_label » (répétable) : compare aussi le "
            "classement à un label Gmail existant. Par défaut : aucune.",
        ),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Ne pas demander confirmation.")] = False,
    show: Annotated[
        int, typer.Option("--show", help="Désaccords affichés par label (avec objet).")
    ] = 15,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Compare le classement de Jev aux labels Gmail existants, sans rien modifier."""
    cfg = _load_config(config)
    try:
        pairs = [parse_pair(text, cfg) for text in compare] if compare else list(DEFAULT_PAIRS)
    except ValueError as exc:
        _fail(str(exc))
    box = _connect_gmail()
    client = _jev_client()
    db_path = _db_path()
    try:
        with run_lock(db_path), client, Database.open(db_path) as db:
            try:
                evaluation = Evaluation(
                    box, client, db, cfg, pairs, user_addresses=_user_addresses()
                )
                _catch_up_senders(evaluation.dry)
                messages = evaluation.messages_to_classify()
                to_ask = evaluation.dry.uncached_count(messages)
                if messages:
                    estimate = jev.cost_usd(to_ask * TOKENS_PER_MAIL_ESTIMATE)
                    typer.echo(
                        f"{len(messages)} mails de référence, dont {to_ask} à envoyer à Jev "
                        f"(coût estimé ≈ {estimate:.2f} $)."
                    )
                    _confirm_cost(to_ask, yes)
                with _progress(len(messages), "Classement") as advance:
                    report = evaluation.classify(progress=advance)
                results = evaluation.compare()
                _print_eval(cfg, box, results, show)
                agreement = corrections_agreement(db, cfg, evaluation.dry.fingerprints)
                _print_corrections_agreement(cfg, box, agreement, show)
            except (gmail.GmailError, jev.JevError) as exc:
                _fail(str(exc))
    except AlreadyRunning as exc:
        _fail(str(exc))
    if report.errors:
        typer.echo(f"{len(report.errors)} mail(s) en erreur, non comptés.", err=True)


def _describe(box: gmail.Gmail, message_id: str) -> str:
    try:
        headers = box.get_headers(message_id, ["From", "Subject"])
    except gmail.GmailError:
        return message_id
    sender = str(headers.get("From") or "")[:30]
    subject = str(headers.get("Subject") or "(sans objet)")[:60]
    return f"{message_id}  {sender:<30}  {subject}"


def _print_eval(cfg: Config, box: gmail.Gmail, results: list, show: int) -> None:
    for result in results:
        name = cfg.by_id[result.label_id].name
        typer.echo(f"\n« {result.gmail_name} » face à {name}")
        if not result.found:
            typer.echo("  Label introuvable dans Gmail : rien à comparer.")
            continue
        typer.echo(
            f"  {result.reference} mails de référence, {result.population} mails comparés · "
            f"accord {100 * result.agreement:.1f} % · rappel {100 * result.recall:.1f} % · "
            f"précision {100 * result.precision:.1f} %"
        )
        for title, ids in (
            (f"Référence sans {name} (oubli)", result.missed),
            (f"{name} sans la référence (ajout)", result.extra),
        ):
            if not ids:
                continue
            typer.echo(f"  {title} : {len(ids)}")
            for message_id in ids[:show]:
                typer.echo(f"    {_describe(box, message_id)}")
            if len(ids) > show:
                typer.echo(f"    … et {len(ids) - show} autre(s)")


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f} %" if whole else "–"


def _print_corrections_agreement(
    cfg: Config, box: gmail.Gmail, result: CorrectionsAgreement, show: int
) -> None:
    """Accord avec les corrections d'Alexis (spec v2), seuils par défaut puis appris."""
    total = result.corrections
    typer.echo(
        f"\nAccord avec tes corrections : {total} correction(s) sur {result.mails} mail(s)"
        " (chaque mail corrigé est mis de côté à tour de rôle : ce qui est appris pour lui "
        "vient seulement des autres corrections)"
    )
    if result.skipped:
        typer.echo(f"  {result.skipped} mail(s) corrigé(s) sans notes à jour, non comptés.")
    if not total:
        typer.echo("  Aucune correction à comparer.")
    else:
        typer.echo(
            f"  Seuils par défaut : {result.default_ok}/{total} "
            f"({_percent(result.default_ok, total)})"
        )
        typer.echo(
            f"  Avec l'apprentissage : {result.learned_ok}/{total} "
            f"({_percent(result.learned_ok, total)})"
        )
        typer.echo(f"\n  {'Label':<30} {'corrections':>11}  {'défaut':>7}  {'appris':>7}")
        for label_id, item in sorted(result.labels.items(), key=lambda kv: -kv[1].corrections):
            label = cfg.by_id.get(label_id)
            name = label.name if label else label_id
            typer.echo(
                f"  {name:<30} {item.corrections:>11}  {item.default_ok:>7}  {item.learned_ok:>7}"
            )
    names = {label.id: label.name for label in cfg.labels}
    changed = result.uncorrected_changed
    detail = ", ".join(
        f"{key[0]}{names.get(key[1:], key[1:])} {count}"
        for key, count in sorted(result.changes.items(), key=lambda kv: (kv[0][1:], kv[0]))
    )
    typer.echo(
        f"\nMails non corrigés que l'apprentissage change : {len(changed)} sur "
        f"{result.uncorrected}" + (f" ({detail})" if detail else "")
    )
    for message_id in changed[:show]:
        typer.echo(f"    {_describe(box, message_id)}")
    if len(changed) > show:
        typer.echo(f"    … et {len(changed) - show} autre(s)")


@app.command()
def explain(
    message_id: Annotated[
        str, typer.Argument(help="Identifiant Gmail du mail (voir `mailsort messages`).")
    ],
    text_only: Annotated[
        bool, typer.Option("--text-only", help="N'appelle pas Jev : affiche seulement le texte.")
    ] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Affiche ce que Jev reçoit pour un mail Gmail, puis ses probabilités et les labels décidés.
    Ne modifie rien dans Gmail."""
    cfg = _load_config(config)
    box = _connect_gmail()
    try:
        message = box.get_message(message_id)
        thread = box.thread_info(message.thread_id)
        addresses = [box.profile_email(), *_user_addresses()]
    except gmail.GmailError as exc:
        _fail(str(exc))

    summary = summarize(
        message.headers,
        message.plain,
        message.html,
        message.attachments,
        user_addresses=addresses,
        user_replied=thread.user_replied,
    )
    if gmail.is_excluded(message):
        excluded = sorted(message.label_ids & gmail.EXCLUDED_LABELS)
        typer.echo(f"⚠ Ce mail serait ignoré par le tri ({', '.join(excluded)}).")
    state = summary.to_state()
    for key, value in state.items():
        if key != "body":
            typer.echo(f"{key} : {value}")
    typer.echo(
        f"Dernier message du fil envoyé par toi : {'oui' if thread.last_from_user else 'non'}"
    )
    typer.echo("─" * 60)
    typer.echo(summary.body.text)
    typer.echo("─" * 60)
    if text_only:
        return

    try:
        with jev.JevClient.from_env() as client:
            result = jev.classify(client, cfg, state, user_replied_last=thread.last_from_user)
    except jev.JevError as exc:
        _fail(str(exc))
    _print_classification(cfg, summary, result)


@app.command()
def clean(eml: EmlPath) -> None:
    """Affiche le texte nettoyé d'un fichier .eml, tel que Jev le recevrait (sans réseau)."""
    message = load_eml(eml)
    plain, html = bodies_from_message(message)
    subject = str(message["subject"] or "")
    result = clean_email_text(plain, html, subject=subject)

    details = [
        f"version {result.source}",
        f"{len(result.text)} caractères (≈ {len(result.text) // CHARS_PER_TOKEN} tokens)",
    ]
    if result.forwarded:
        details.append("transfert")
    if result.truncated:
        details.append("tronqué")
    typer.echo(f"Objet : {subject}")
    typer.echo(" · ".join(details))
    attachments = attachment_names(message)
    if attachments:
        typer.echo(f"Pièces jointes : {', '.join(attachments)}")
    typer.echo("─" * 60)
    typer.echo(result.text)


@app.command()
def classify(eml: EmlPath, config: ConfigPath = Path("labels.yaml")) -> None:
    """Classe un fichier .eml avec Jev et affiche probabilités et labels (sans toucher Gmail)."""
    cfg = _load_config(config)
    message = load_eml(eml)
    summary = summarize_message(message, user_addresses=_user_addresses())
    try:
        with jev.JevClient.from_env() as client:
            result = jev.classify(client, cfg, summary.to_state())
    except jev.JevError as exc:
        _fail(str(exc))
    _print_classification(cfg, summary, result)


def _print_classification(cfg: Config, summary: MailSummary, result: jev.Classification) -> None:
    by_id = cfg.by_id
    decision = result.decision
    mark = {True: "✔", False: " "}

    typer.echo(f"Objet : {summary.subject}")
    typer.echo(
        f"Texte : version {summary.body.source} · {len(summary.body.text)} caractères"
        + (" · tronqué" if summary.body.truncated else "")
    )
    typer.echo(
        f"Jev ({result.model}) : {result.calls} appel(s) · {result.input_tokens} tokens"
        f" · {result.cost_usd:.6f} $"
    )

    types = cfg.settings.types
    typer.echo(
        f"\nType (seuil {types.primary_min:.2f}, ou {types.primary_pair_sum:.2f} pour deux types)"
    )
    for option, probability in sorted(
        result.probabilities[TYPE_QUESTION].items(), key=lambda item: -item[1]
    ):
        name = "None of the above" if option == NONE_OPTION else by_id[option].name
        typer.echo(f"  {mark[option == decision.primary_type]} {name:<28} {probability:.2f}")

    if result.secondary is None:
        typer.echo("Second passage : non demandé")
    else:
        candidate = result.secondary.candidate
        second = result.probabilities[SECONDARY_TYPE_QUESTION].get(candidate, 0.0)
        typer.echo(
            f"Second passage : {by_id[candidate].name} {second:.2f}"
            f" (seuil {types.secondary_min:.2f}) {mark[decision.secondary_type == candidate]}"
        )

    doubtful = {d.label_id for d in decision.doubts}
    typer.echo("\nQuestions oui/non")
    for label in cfg.yes_no_labels:
        probability = result.probabilities[label.id]["yes"]
        if label.id in decision.labels:
            flag = "✔"
        elif label.id in doubtful:
            flag = "?"
        elif label.id in decision.blocked:
            flag = "⊘"
        else:
            flag = " "
        typer.echo(
            f"  {flag} {label.name:<28} {probability:.2f} (seuil {cfg.threshold_for(label):.2f})"
        )

    names = [by_id[i].name for i in sorted(decision.labels, key=list(by_id).index)]
    typer.echo(f"\nLabels posés : {', '.join(names) if names else 'aucun'}")
    if decision.blocked:
        blocked = ", ".join(by_id[i].name for i in sorted(decision.blocked))
        typer.echo(f"Bloqués par une protection : {blocked}")
    reasons = list(decision.review_reasons)
    landmark = reasons.pop() if decision.no_landmark else None
    for reason in reasons:
        typer.echo(f"Doute, label non posé : {reason}")
    if landmark is not None:
        typer.echo(f"🤔 To Review : {landmark}")


@corrections_app.callback(invoke_without_command=True)
def corrections(
    ctx: typer.Context,
    show: Annotated[
        int, typer.Option("--show", help="Corrections affichées par label (avec objet).")
    ] = 10,
    summary: Annotated[
        bool,
        typer.Option("--summary", help="Synthèse : labels les plus corrigés, et dans quel sens."),
    ] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Liste les corrections manuelles par label, avec la probabilité donnée par Jev."""
    if ctx.invoked_subcommand is not None:
        return
    cfg = _load_config(config)
    db_path = _db_path()
    if not db_path.exists():
        typer.echo("Aucune base : aucun passage n'a encore eu lieu.")
        return
    if summary:
        _corrections_summary(cfg, db_path)
        return
    with Database.open(db_path) as db:
        grouped = db.corrections_by_label()
    if not grouped:
        typer.echo("Aucune correction manuelle enregistrée.")
        return
    box: gmail.Gmail | None = None
    try:
        box = gmail.Gmail.connect(gmail.token_path())
    except gmail.GmailError:
        typer.echo("(Gmail inaccessible : objets des mails non affichés.)", err=True)
    for label_id, items in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
        label = cfg.by_id.get(label_id)
        name = label.name if label else f"{label_id} (retiré du fichier)"
        added = sum(1 for c in items if c.action == "added")
        typer.echo(
            f"\n{name} : {len(items)} correction(s), {added} ajout(s), "
            f"{len(items) - added} retrait(s)"
        )
        for item in items[:show]:
            action = "ajouté " if item.action == "added" else "retiré "
            probability = "–" if item.probability is None else f"{item.probability:.2f}"
            where = _describe(box, item.message_id) if box else item.message_id
            typer.echo(f"  {item.corrected_at[:10]}  {action} Jev {probability:>4}  {where}")
        if len(items) > show:
            typer.echo(f"  … et {len(items) - show} autre(s)")


def _corrections_summary(cfg: Config, db_path: Path) -> None:
    """Synthèse des corrections (plan J3, 3.6.2), sans Gmail ni Jev : labels les plus corrigés et
    dans quel sens, suppressions comptées à part, paires autorisées chez 2 à 4 expéditeurs."""
    try:
        db = Database.open_readonly(db_path)
    except RuntimeError as exc:
        _fail(f"Synthèse indisponible : {exc}.")
        return
    with db:
        rows = db.learning_rows()
        knowledge = _knowledge(db, cfg)
    if not rows:
        typer.echo("Aucune correction enregistrée.")
        return
    by_label: dict[str, Counter[str]] = {}
    for row in rows:
        counts = by_label.setdefault(row.label_id, Counter())
        if row.quarantined:
            counts["quarantine"] += 1
        elif row.source == "trash":
            counts["trash"] += 1
        else:
            counts[row.action] += 1
    typer.echo(f"{len(rows)} correction(s) en vigueur\n")
    typer.echo(f"  {'Label':<32} {'total':>6} {'ajouts':>7} {'retraits':>9} {'corbeille':>10}")
    for label_id, counts in sorted(by_label.items(), key=lambda kv: -sum(kv[1].values())):
        label = cfg.by_id.get(label_id)
        name = label.name if label else f"{label_id} (retiré)"
        line = (
            f"  {name:<32} {sum(counts.values()):>6} {counts['added']:>7} "
            f"{counts['removed']:>9} {counts['trash']:>10}"
        )
        if counts["quarantine"]:
            line += f"   dont {counts['quarantine']} en quarantaine"
        typer.echo(line)
    typer.echo(
        "\nAjout : tu as posé le label ; retrait : tu l'as enlevé ; corbeille : mail trié mis à la"
        " corbeille (acceptation de 🗑️ Deletable)."
    )
    partial = sorted(
        (pair, count) for pair, count in knowledge.pair_senders.items() if 2 <= count < 5
    )
    if partial:
        typer.echo("\nPaires interdites autorisées chez 2 à 4 expéditeurs (partout à partir de 5)")
        for (a, b), count in partial:
            typer.echo(f"  {cfg.by_id[a].name} + {cfg.by_id[b].name} : {count} expéditeurs")


def sender_level(sender: str) -> tuple[str, str]:
    """Niveau d'un expéditeur donné en ligne de commande : « adresse|nom » (nom affiché),
    adresse, ou domaine."""
    key = sender.strip().casefold()
    if "|" in key:
        return key, "name"
    if "@" in key:
        return key, "address"
    return key, "domain"


@learned_app.command("ignore")
def learned_ignore(
    sender: Annotated[
        str,
        typer.Argument(help="Domaine (exemple.fr), adresse, ou « adresse|nom affiché »."),
    ],
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Exclut un expéditeur de l'apprentissage : ses corrections restent verrouillées sur ses
    mails, mais ne créent aucun seuil appris et ne servent pas à l'étape 1 des types ; ses
    notes de Claude sont désactivées. Effet au prochain passage."""
    _load_config(config)
    key, level = sender_level(sender)
    setup_logging()
    try:
        with run_lock(_db_path()), Database.open(_db_path()) as db, db.transaction():
            added = db.ignore_sender(key, level)
    except AlreadyRunning as exc:
        _fail(str(exc))
        return
    if not added:
        typer.echo(f"{key} est déjà ignoré.")
        return
    log.info("Expéditeur ignoré par l'apprentissage : %s (%s).", key, level)
    typer.echo(
        f"{key} ({ {'domain': 'domaine', 'address': 'adresse', 'name': 'nom affiché'}[level] })"
        " ignoré : pris en compte au prochain passage. `mailsort learned unignore` pour revenir."
    )


@learned_app.command("unignore")
def learned_unignore(
    sender: Annotated[str, typer.Argument(help="Expéditeur ignoré à réintégrer.")],
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Réintègre un expéditeur dans l'apprentissage, à partir de ses corrections existantes."""
    _load_config(config)
    key, _ = sender_level(sender)
    setup_logging()
    try:
        with run_lock(_db_path()), Database.open(_db_path()) as db, db.transaction():
            removed = db.unignore_sender(key)
    except AlreadyRunning as exc:
        _fail(str(exc))
        return
    if not removed:
        typer.echo(f"{key} n'était pas ignoré.")
        return
    log.info("Expéditeur réintégré dans l'apprentissage : %s.", key)
    typer.echo(f"{key} réintégré : ses corrections comptent de nouveau au prochain passage.")


@learned_app.command("thresholds")
def learned_thresholds(config: ConfigPath = Path("labels.yaml")) -> None:
    """Seuils appris par expéditeur et par label, expéditeurs incohérents et paires
    autorisées. Calculés à partir des corrections en base, sans Jev ni Gmail ; ne prend pas le
    verrou."""
    cfg = _load_config(config)
    db_path = _db_path()
    if not db_path.exists():
        typer.echo("Aucune base : aucun passage n'a encore eu lieu.")
        return
    try:
        db = Database.open_readonly(db_path)
    except RuntimeError as exc:
        _fail(f"Seuils indisponibles : {exc}.")
        return
    with db:
        knowledge = _knowledge(db, cfg)
    if not knowledge.entries and not knowledge.pair_exceptions:
        typer.echo("Rien d'appris pour l'instant : aucun seuil ne diffère du seuil par défaut.")
        return
    levels = {"domain": "domaine", "address": "adresse", "name": "nom affiché"}
    for label in cfg.labels:
        entries = [e for e in knowledge.entries if e.label_id == label.id]
        if not entries:
            continue
        typer.echo(f"\n{label.name} (par défaut {entry_value(entries[0].default)})")
        for entry in entries:
            if entry.status == "incoherent":
                state = "incohérent (seuil par défaut)"
                if knowledge.resolved_by_neighbors(entry):
                    state += ", réglé par les mails corrigés proches"
            else:
                state = entry_value(entry.threshold)
                if entry.status == "saturated":
                    state += " (seuil saturé)"
            typer.echo(
                f"  {entry.sender:<40} {levels[entry.level]:<12} {state:<30} "
                f"{entry.corrections} correction(s)"
            )
    if knowledge.pair_exceptions:
        typer.echo("\nPaires interdites autorisées")
        for a, b, sender in sorted(knowledge.pair_exceptions):
            where = "partout" if sender == "*" else sender
            typer.echo(f"  {cfg.by_id[a].name} + {cfg.by_id[b].name} : {where}")


def _knowledge(db: Database, cfg: Config) -> Knowledge:
    """Ce qui est appris, calculé comme le ferait un passage (descriptions et notes apprises
    comprises), sans Jev ni Gmail."""
    model = os.environ.get("JEV_MODEL") or jev.DEFAULT_MODEL
    learned = Learned.load(db, cfg)
    effective = learned.effective_config(cfg)
    fingerprints = QuestionFingerprints(
        jev.stored_fingerprints(effective, model), effective, learned
    )
    return Knowledge.build(LearningData.load(db), effective, fingerprints)


@learned_app.command("notes")
def learned_notes(config: ConfigPath = Path("labels.yaml")) -> None:
    """Descriptions apprises et notes d'expéditeur (proposées par Claude, vérifiées par Jev),
    et dossiers Claude en cours. Ne prend pas le verrou."""
    cfg = _load_config(config)
    db_path = _db_path()
    if not db_path.exists():
        typer.echo("Aucune base : aucun passage n'a encore eu lieu.")
        return
    try:
        db = Database.open_readonly(db_path)
    except RuntimeError as exc:
        _fail(f"Notes indisponibles : {exc}.")
        return
    with db:
        learned = Learned.load(db, cfg)
        dossiers = db.dossiers()
    if not learned.versions and not dossiers:
        typer.echo("Rien d'appris par Claude pour l'instant.")
        return
    for label_id, version in sorted(learned.versions.items()):
        label = cfg.by_id.get(label_id)
        typer.echo(
            f"\n{label.name if label else label_id} — version {version.version} "
            f"({version.origin}, {_when(version.created_at)})"
        )
        if version.description:
            state = " (abandonnée : labels.yaml a changé)" if label_id in learned.stale else ""
            typer.echo(f"  Description{state} : {version.description}")
        for sender, note in sorted(version.sender_notes.items()):
            typer.echo(f"  Note pour {sender} : {note}")
    waiting = [d for d in dossiers if d.status in ("queued", "verifying")]
    if waiting:
        typer.echo("\nDossiers en cours")
        for d in waiting:
            state = "en attente" if d.status == "queued" else "en vérification"
            typer.echo(f"  n°{d.id} {d.label_id} : {state} depuis le {_when(d.opened_at)}")


@learned_app.command("propose")
def learned_propose(
    label: Annotated[str, typer.Argument(help="Label pour lequel jouer un dossier Claude.")],
    force: Annotated[
        bool,
        typer.Option("--force", help="Envoyer le dossier même si aucun ne s'ouvrirait."),
    ] = False,
    no_verify: Annotated[
        bool, typer.Option("--no-verify", help="Appeler Claude sans vérifier par Jev.")
    ] = False,
    max_mails: Annotated[
        int | None,
        typer.Option("--max-mails", help="Mails notés par Jev au plus pour la vérification."),
    ] = None,
    show: Annotated[
        bool, typer.Option("--show", help="Afficher le dossier envoyé à Claude.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Ne pas demander confirmation.")] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Joue un dossier Claude à blanc (plan J3, 3.5) : vrai appel à Claude, contrôles, puis
    vérification par Jev, sans rien enregistrer ni modifier dans Gmail. À lancer sur une copie
    de la base."""
    cfg = _load_config(config)
    if label not in cfg.by_id:
        _fail(f"Label inconnu dans labels.yaml : {label}")
    claude = _claude_client()
    if claude is None:
        _fail("ANTHROPIC_API_KEY manquante : la renseigner dans .env.")
        return
    if not yes and _interactive():
        typer.confirm(
            "Ceci appelle Claude (quelques centimes) puis Jev pour la vérification "
            "(≈ 0,20 $ pour 1 000 mails). Continuer ?",
            abort=True,
        )
    box = _connect_gmail(authorize_if_missing=True)
    client = _jev_client()
    db_path = _db_path()
    try:
        with run_lock(db_path), client, Database.open(db_path) as db:
            dry = DryRun(box, client, db, cfg, user_addresses=_user_addresses())
            _catch_up_senders(dry)
            work = DossierWork(dry, claude)  # type: ignore[arg-type]
            typer.echo("Dossier à blanc : rien n'est enregistré ni modifié dans Gmail.")
            try:
                with _progress(len(db.message_ids("done")), "Vérification par Jev") as advance:
                    bar = getattr(advance, "bar", None)
                    result = work.rehearse(
                        label,
                        force=force,
                        verify=not no_verify,
                        max_mails=max_mails,
                        on_mail=advance,
                        on_plan=(lambda total: setattr(bar, "length", total)) if bar else None,
                    )
            except ValueError as exc:
                _fail(str(exc))
                return
            except (ClaudeError, gmail.GmailError, jev.JevError) as exc:
                _fail(str(exc))
                return
    except AlreadyRunning as exc:
        _fail(str(exc))
        return
    _print_rehearsal(cfg, result, show)


def _print_rehearsal(cfg: Config, result: Rehearsal, show: bool) -> None:
    name = cfg.by_id[result.label_id].name
    kind = "note seulement" if result.kind == "note_only" else "description et notes"
    typer.echo(f"\nDossier {name} ({kind}) : {result.mails} mail(s) envoyés à Claude.")
    typer.echo(
        "Expéditeurs incohérents : " + (", ".join(result.senders) if result.senders else "aucun")
    )
    if show:
        typer.echo("─" * 60)
        typer.echo(result.dossier)
        typer.echo("─" * 60)
    answer = result.answer
    if answer is None:
        return
    typer.echo(
        f"Claude ({answer.model}) : {answer.input_tokens} + {answer.output_tokens} tokens, "
        f"{answer.cost_usd:.4f} $"
    )
    proposal = answer.proposal
    typer.echo(f"Raisonnement : {proposal.get('reasoning', '')}")
    typer.echo(f"Description proposée : {proposal.get('description') or 'aucune'}")
    for item in proposal.get("sender_notes") or []:
        typer.echo(f"Note pour {item.get('sender')} : {item.get('note')}")
    examined = result.examined
    if examined is not None and examined.status is not None:
        state = "rejetée" if examined.status == "rejected" else "sans suite"
        typer.echo(f"Proposition {state} : {examined.reason}")
        return
    verdict = result.verdict
    if verdict is None:
        typer.echo("Contrôles passés ; vérification par Jev non demandée.")
        return
    typer.echo(
        f"Vérification par Jev : {result.jev_mails} mail(s), "
        f"{jev.cost_usd(result.jev_tokens):.4f} $"
        + ("" if result.complete else " (partielle : --max-mails atteint)")
    )
    typer.echo(
        f"  Mails corrigés justes : {verdict.right_old} avant, {verdict.right_new} avec la "
        f"proposition (sur {verdict.corrected})"
    )
    if verdict.became_wrong:
        typer.echo(f"  Justes qui deviendraient faux : {', '.join(verdict.became_wrong)}")
    typer.echo(f"  Mails non corrigés changés : {verdict.changed} sur {verdict.uncorrected}")
    for message_id, change in verdict.changed_mails[:30]:
        sender, subject = result.headers.get(message_id, ("", ""))
        typer.echo(f"    {message_id}  {change:<14} {sender[:30]:<30}  {subject[:60]}")
    if len(verdict.changed_mails) > 30:
        typer.echo(f"    … et {len(verdict.changed_mails) - 30} autre(s)")
    typer.echo(
        "Décision : "
        + ("adoptée" if result.refusal is None else f"refusée ({result.refusal})")
        + " — rien n'est appliqué à blanc."
    )


@learned_app.command("rollback")
def learned_rollback(
    label: Annotated[str, typer.Argument(help="Label dont annuler la dernière version apprise.")],
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Revient à la version précédente apprise pour ce label (description et notes de Claude
    seulement). Aucun dossier ne se rouvre sur ce label sans nouvelles corrections."""
    cfg = _load_config(config)
    if label not in cfg.by_id:
        _fail(f"Label inconnu dans labels.yaml : {label}")
    setup_logging()
    db_path = _db_path()
    try:
        with run_lock(db_path), Database.open(db_path) as db:
            versions = db.label_versions(label)
            active = [v for v in versions if v.status == "active"]
            if not active:
                typer.echo(f"Rien à annuler : aucune version apprise active pour {label}.")
                return
            current = active[0]
            earlier = [
                v for v in versions if v.version < current.version and v.origin != "rollback"
            ]
            previous = earlier[-1] if earlier else None
            knowledge = _knowledge(db, cfg)
            points = [p for p in knowledge.usable if p.label_id == label]
            with db.transaction():
                db.add_version(
                    label,
                    description=previous.description if previous else None,
                    sender_notes=previous.sender_notes if previous else {},
                    base_fingerprint=previous.base_fingerprint
                    if previous
                    else current.base_fingerprint,
                    origin="rollback",
                )
                db.set_state(ROLLBACK_STATE.format(label=label), corrections_fingerprint(points))
            export_yaml(db, cfg, learned_yaml_path())
    except AlreadyRunning as exc:
        _fail(str(exc))
        return
    target = f"version {previous.version}" if previous else "labels.yaml"
    log.info("Rollback de %s : retour à %s.", label, target)
    typer.echo(
        f"{cfg.by_id[label].name} : retour à {target}. Les mails concernés seront renotés par Jev"
        " aux prochains passages."
    )


def entry_value(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


@corrections_app.command("release")
def corrections_release(
    label: Annotated[
        str | None,
        typer.Argument(help="Label dont libérer la quarantaine (par défaut : tous)."),
    ] = None,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Libère les corrections en quarantaine (v2.1, correction 10) : c'étaient de vraies
    corrections, elles sont apprises au prochain passage."""
    cfg = _load_config(config)
    if label is not None and label not in cfg.by_id:
        _fail(f"Label inconnu dans labels.yaml : {label}")
    setup_logging()
    db_path = _db_path()
    monitor = Monitor.from_env()
    try:
        with run_lock(db_path), Database.open(db_path) as db, db.transaction():
            released = db.release_quarantine(label)
            quarantines = json.loads(db.get_state(QUARANTINE_STATE) or "{}")
            opened = _open_alerts(db)
            for label_id in released:
                quarantines.pop(label_id, None)
                key = f"quarantine:{label_id}"
                if key in opened:
                    monitor.resolve(key)
                    opened.discard(key)
            db.set_state(QUARANTINE_STATE, json.dumps(quarantines))
            db.set_state(OPEN_ALERTS_STATE, json.dumps(sorted(opened)))
    except AlreadyRunning as exc:
        _fail(str(exc))
    if not released:
        typer.echo("Aucune correction en quarantaine.")
        return
    for label_id, count in released.items():
        name = cfg.by_id[label_id].name if label_id in cfg.by_id else label_id
        log.info("Quarantaine libérée : %d correction(s) sur %s.", count, label_id)
        typer.echo(f"{name} : {count} correction(s) libérée(s).")
    typer.echo("Elles seront apprises au prochain passage.")


@labels_app.command("check")
def labels_check(config: ConfigPath = Path("labels.yaml")) -> None:
    """Valide labels.yaml sans rien toucher, et résume son contenu."""
    cfg = _load_config(config)
    counts = Counter(label.family for label in cfg.labels)
    summary = ", ".join(f"{counts[f]} {f}" for f in FAMILIES if counts[f])
    disabled = [label.id for label in cfg.labels if not label.enabled]
    typer.echo(f"{config} valide : {len(cfg.labels)} labels ({summary}).")
    if disabled:
        typer.echo(f"Désactivés : {', '.join(disabled)}.")


@labels_app.command("delete")
def labels_delete(
    label_id: Annotated[str, typer.Argument(help="Identifiant du label dans labels.yaml.")],
    confirm: Annotated[bool, typer.Option("--confirm", help="Confirme la suppression.")] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Supprime de Gmail un label retiré de labels.yaml (les mails restent, sans ce label)."""
    cfg = _load_config(config)
    if label_id in cfg.by_id:
        _fail(
            f"« {label_id} » est encore dans labels.yaml : le retirer du fichier d'abord "
            "(ou le désactiver avec enabled: false pour le garder sans l'évaluer)."
        )
    db_path = _db_path()
    with Database.open(db_path) as db:
        link = db.gmail_labels().get(label_id)
        if link is None or label_id.startswith(PARENT_KEY.split("{")[0]):
            _fail(f"Aucun label Gmail connu pour « {label_id} ».")
        if not confirm:
            _fail(
                f"Supprimerait le label Gmail « {link.name} ». Les mails restent, ils perdent "
                "seulement ce label. Relancer avec --confirm pour le faire."
            )
        box = _connect_gmail()
        setup_logging()
        try:
            with run_lock(db_path):
                with suppress(gmail.GmailNotFoundError):  # déjà supprimé dans Gmail
                    box.delete_label(link.gmail_id)
                with db.transaction():
                    db.forget_label(label_id)
                    db.delete_gmail_label(label_id)
        except AlreadyRunning as exc:
            _fail(str(exc))
        except gmail.GmailError as exc:
            _fail(str(exc))
    log.info("Label supprimé de Gmail : %s (%s)", link.name, label_id)
    typer.echo(f"Label « {link.name} » supprimé de Gmail.")


@labels_app.command("clear-to-reply")
def labels_clear_to_reply(
    confirm: Annotated[bool, typer.Option("--confirm", help="Confirme le retrait.")] = False,
    config: ConfigPath = Path("labels.yaml"),
) -> None:
    """Retire ✉️ To Reply de tous les mails où le programme l'a posé (pas ceux posés à la main).

    Ce retrait n'est pas une correction. Au passage suivant, To Reply revient seulement sur les
    mails reçus depuis moins de `reply_max_age_days` jours qui le méritent encore.
    """
    cfg = _load_config(config)
    db_path = _db_path()
    with Database.open(db_path) as db:
        link = db.gmail_labels().get(REPLY_LABEL_ID)
        message_ids = db.messages_with_label(REPLY_LABEL_ID)
        if link is None or not message_ids:
            typer.echo("Aucun ✉️ To Reply posé par le programme : rien à retirer.")
            return
        now = time.time()
        records = {m: db.get_message(m) for m in message_ids}
        recent = sum(
            1
            for record in records.values()
            if record is not None and not reply_too_old(cfg, record.internal_date, now)
        )
        days = cfg.settings.reply_max_age_days
        if not confirm:
            _fail(
                f"Retirerait ✉️ To Reply de {len(message_ids)} mail(s), sans compter de "
                f"correction. {recent} reçu(s) depuis moins de {days} jours le retrouveront au "
                "passage suivant s'ils le méritent encore. Relancer avec --confirm pour le faire."
            )
        box = _connect_gmail()
        setup_logging()
        done = 0
        try:
            with run_lock(db_path):
                for message_id in message_ids:
                    with db.transaction():
                        db.add_intents(message_id, remove=[REPLY_LABEL_ID])
                    with suppress(gmail.GmailNotFoundError):  # mail supprimé entre-temps
                        box.modify_labels(message_id, [], [link.gmail_id])
                    with db.transaction():
                        db.forget_applied(message_id, REPLY_LABEL_ID)
                        db.confirm_intents(message_id)
                    done += 1
        except AlreadyRunning as exc:
            _fail(str(exc))
        except gmail.GmailError as exc:
            _fail(f"{exc}\n{done} mail(s) traité(s) ; relancer la commande pour finir.")
    log.info("✉️ To Reply retiré à la main de %d mail(s) (clear-to-reply)", done)
    typer.echo(
        f"✉️ To Reply retiré de {done} mail(s). Au passage suivant, il revient seulement sur "
        f"les mails de moins de {days} jours qui le méritent encore ({recent} au plus)."
    )


@db_app.command("backup")
def db_backup(
    keep: Annotated[
        int, typer.Option("--keep", min=1, help="Nombre de sauvegardes gardées.")
    ] = DEFAULT_KEEP,
) -> None:
    """Sauvegarde la base à chaud dans backups/ (lancée avant chaque déploiement).

    Ne prend pas le verrou et ne modifie jamais la base : elle marche pendant un passage, et
    même sur une base d'une version plus récente du programme."""
    setup_logging()
    db_path = _db_path()
    try:
        result = backup_database(db_path, keep=keep)
    except BackupError as exc:
        log.error("Sauvegarde de la base impossible : %s", exc)
        _fail(f"Sauvegarde impossible : {exc}", code=EXIT_STORAGE)
        return
    if result is None:
        typer.echo(f"Aucune base ({db_path}) : rien à sauvegarder.")
        return
    typer.echo(
        f"Sauvegarde vérifiée : {result.path} ({result.size / 1_000_000:.1f} Mo). "
        f"{keep} gardées au plus."
    )


def _when(value: object) -> str:
    """Date ISO enregistrée (UTC) → heure locale lisible."""
    try:
        moment = datetime.fromisoformat(str(value)).astimezone()
    except ValueError:
        return str(value)
    return moment.strftime("%d/%m/%Y %H:%M")


def _size(octets: int) -> str:
    if octets < 1_000_000:
        return f"{octets / 1000:.0f} Ko"
    return f"{octets / 1_000_000:.1f} Mo"


@app.command()
def status(config: ConfigPath = Path("labels.yaml")) -> None:
    """État de mailsort : dernier passage, erreurs, accès Gmail, dépense du mois, mails en
    attente, place prise. Ne prend pas le verrou et ne se connecte pas à Gmail : marche
    pendant un passage."""
    db_path = _db_path()
    if not db_path.exists():
        typer.echo(f"Aucune base ({db_path}) : aucun passage n'a encore eu lieu.")
        return
    try:
        limits = load_config(config).limits
        config_note = ""
    except ConfigError as exc:
        limits = Limits()
        config_note = f" (plafonds par défaut : {config} invalide, {len(exc.errors)} erreur(s))"
    try:
        db = Database.open_readonly(db_path)
    except RuntimeError as exc:  # structure d'une autre version : rien n'est touché
        _fail(f"État indisponible : {exc}.")
        return
    except sqlite3.Error as exc:
        _fail(f"Base illisible : {exc}", code=EXIT_STORAGE)
        return
    with db:
        ok, failed = db.last_runs()
        gmail_state = json.loads(db.get_state("gmail_access") or "null")
        spend = db.month_spend(month_key(time.time()))
        counts = db.message_counts()
        corrections = db.corrections_count()
        text_size = db.corrections_size()
        learned_rows = db.learned_thresholds()
        dossiers = db.dossiers()
        versions = db.active_versions()
        quarantined = db.quarantined_counts()
        intents = len(db.pending_intents())
        open_alerts = sorted(json.loads(db.get_state(OPEN_ALERTS_STATE) or "[]"))
        jev_passes = int(db.get_state("jev_failed_passes") or 0)

    if ok is None:
        typer.echo("Dernier passage réussi : aucun")
    else:
        stats = ok.get("stats") or {}
        typer.echo(
            f"Dernier passage réussi : {_when(ok['finished_at'])} "
            f"({stats.get('total', 0)} mails triés, {stats.get('new', 0)} nouveaux, "
            f"{stats.get('corrections', 0)} corrections)"
        )
    if failed is None:
        typer.echo("Dernière erreur : aucune depuis")
    else:
        typer.echo(f"Dernière erreur : {_when(failed['started_at'])} — {failed['error']}")
    if gmail_state is None:
        typer.echo("Accès Gmail : pas encore vérifié")
    elif gmail_state.get("ok"):
        typer.echo(f"Accès Gmail : OK (vérifié le {_when(gmail_state['at'])})")
    else:
        typer.echo(
            f"Accès Gmail : REFUSÉ depuis le {_when(gmail_state['at'])} — "
            "`mailsort auth` sur le Mac (README, « Reconnecter Gmail »)"
        )
    if jev_passes:
        typer.echo(f"Jev : aucun appel réussi depuis {jev_passes} passage(s)")
    typer.echo(f"Dépense de {month_name(spend.month)} : {spend.describe(limits)}{config_note}")
    typer.echo(
        f"Mails : {counts['done']} triés, {counts['pending']} en attente, "
        f"{counts['own']} de tes adresses (jamais triés)"
    )
    if intents:
        typer.echo(
            f"Écritures interrompues : {intents} mail(s), remis d'accord au prochain passage"
        )
    typer.echo(f"Corrections : {corrections} (texte gardé : {_size(text_size)})")
    if quarantined:
        typer.echo(
            "Quarantaine : "
            + ", ".join(f"{label} {count}" for label, count in quarantined.items())
            + " (`mailsort corrections release` pour les libérer)"
        )
    incoherent = sum(1 for row in learned_rows if row["status"] == "incoherent")
    learned_line = f"Seuils appris : {len(learned_rows) - incoherent}"
    if incoherent:
        learned_line += f", {incoherent} expéditeur(s) incohérent(s)"
    if ok is not None:
        learned_stats = (ok.get("stats") or {}).get("learned") or {}
        if learned_stats.get("changed"):
            learned_line += (
                f" ; {learned_stats['changed']} modifié(s) au dernier passage, "
                f"{learned_stats.get('mails', 0)} mail(s) changé(s)"
            )
    typer.echo(learned_line)
    applied = [d for d in dossiers if d.status == "applied"]
    queued = sum(1 for d in dossiers if d.status == "queued")
    verifying = sum(1 for d in dossiers if d.status == "verifying")
    claude_line = (
        f"Claude : {len(applied)} changement(s) appliqué(s)"
        + (f" (dernier le {_when(applied[-1].closed_at)})" if applied else "")
        + f", {sum(1 for v in versions.values() if v.description or v.sender_notes)}"
        f" label(s) avec une description ou des notes apprises ; dossiers : {queued} en"
        f" attente, {verifying} en vérification ; dépense du mois {spend.claude:.2f} $ sur"
        f" {limits.claude_monthly_budget_usd:g} $"
    )
    typer.echo(claude_line)
    backups = list_backups(db_path)
    if backups:
        total = sum(b.stat().st_size for b in backups)
        last = datetime.fromtimestamp(backups[-1].stat().st_mtime)
        typer.echo(
            f"Sauvegardes : {len(backups)} ({_size(total)}), dernière le "
            f"{last:%d/%m/%Y %H:%M} ({backups[-1].name})"
        )
    else:
        typer.echo("Sauvegardes : aucune")
    typer.echo(f"Alertes ouvertes : {', '.join(open_alerts) if open_alerts else 'aucune'}")
    typer.echo(f"Liste des suffixes publics : version {psl_version()}")
