"""Nouvelle version du programme ou de `labels.yaml` : ne jamais perdre ce qui est appris
(spec v2, « Nouvelle version du programme » ; plan J3, 3.6.1).

Au début de chaque vrai passage, `labels.yaml` est comparé, label par label, à la photo prise
au passage précédent (gardée en base). Chaque ligne du tableau de la spec a son traitement :

- aucun changement pour ce label : tout est gardé ;
- description modifiée : description apprise abandonnée (archivée), notes gardées ; adoptée sans
  rien redemander à Jev si `labels.yaml` reprend exactement le texte appris ;
- nom modifié (même id) : tout est gardé ;
- label supprimé : version apprise archivée, plus appliquée ;
- seuil par défaut modifié : seuils appris recalculés ;
- type ajouté ou retiré : profils redemandés à Jev, puis seuils de type recalculés ;
- label qui change de famille : comme supprimé puis ajouté, version archivée ;
- paires interdites modifiées : exceptions apprises de ces paires reparties de zéro ;
- fractions des règles de type modifiées : seuils de type recalculés.

Les recalculs et les nouvelles questions à Jev découlent des empreintes : il suffit ici de
traiter ce qui est en base (versions apprises, paires) et d'écrire le journal.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from mailsort.clean import CLEAN_VERSION
from mailsort.config import Config, _normalize_text
from mailsort.db import Database
from mailsort.engine import forbidden_pair
from mailsort.jev import PROMPT_VERSION
from mailsort.versions import base_fingerprint

log = logging.getLogger("mailsort")

SNAPSHOT_STATE = "config_snapshot"


def snapshot(config: Config, model: str) -> dict[str, Any]:
    """Photo de ce qui compte pour l'apprentissage dans `labels.yaml`."""
    types = [t.id for t in config.types]
    settings = config.settings.types
    return {
        "labels": {
            label.id: {
                "family": label.family,
                "name": label.name,
                "description": base_fingerprint(label),
                "threshold": config.default_threshold(label),
                "enabled": label.enabled,
            }
            for label in config.labels
        },
        "types": types,
        "forbidden_pairs": sorted(
            sorted([a, b])
            for i, a in enumerate(types)
            for b in types[i + 1 :]
            if forbidden_pair(config, a, b)
        ),
        "fractions": [
            settings.primary_min,
            settings.primary_pair_sum,
            settings.secondary_trigger,
            settings.secondary_min,
        ],
        "jev": [model, PROMPT_VERSION, CLEAN_VERSION],
    }


def reconcile(db: Database, config: Config, model: str) -> list[str]:
    """Compare `labels.yaml` à la photo du passage précédent, applique le tableau de la spec
    aux versions apprises et aux paires, enregistre la nouvelle photo. Renvoie les lignes du
    journal (aussi écrites dans le journal). À appeler dans une transaction."""
    raw = db.get_state(SNAPSHOT_STATE)
    previous: dict[str, Any] | None = json.loads(raw) if raw else None
    current = snapshot(config, model)
    before = (previous or {}).get("labels", {})
    lines: list[str] = []

    # Versions apprises ----------------------------------------------------------
    for label_id, version in sorted(db.active_versions().items()):
        label = config.by_id.get(label_id)
        old = before.get(label_id)
        if label is None or not label.enabled:
            db.archive_version(label_id)
            lines.append(f"{label_id} : label retiré, version apprise archivée (plus appliquée).")
            continue
        if old is not None and old["family"] != label.family:
            db.archive_version(label_id)
            lines.append(
                f"{label_id} : passé de {old['family']} à {label.family}, traité comme un"
                " nouveau label : version apprise et notes archivées."
            )
            continue
        new_base = base_fingerprint(label)
        if version.base_fingerprint == new_base:
            continue
        if version.description and _normalize_text(version.description) == label.description:
            origin, message = (
                "adopted",
                "labels.yaml reprend la description apprise : adoptée, rien n'est redemandé à Jev.",
            )
        elif version.description:
            origin, message = (
                "labels_yaml",
                "description modifiée dans labels.yaml : la tienne l'emporte, la description"
                " apprise est archivée ; notes d'expéditeur gardées ; mails renotés par Jev puis"
                " seuils recalculés.",
            )
        else:
            origin, message = (
                "labels_yaml",
                "description modifiée dans labels.yaml : notes d'expéditeur gardées ; mails"
                " renotés par Jev puis seuils recalculés.",
            )
        db.add_version(
            label_id,
            description=None,
            sender_notes=version.sender_notes,
            base_fingerprint=new_base,
            origin=origin,
        )
        lines.append(f"{label_id} : {message}")

    # Le reste ne se voit qu'en comparant à la photo précédente -----------------
    if previous is not None:
        now = current["labels"]
        for label_id in sorted(set(before) - set(now)):
            if not any(label_id in line for line in lines):
                lines.append(f"{label_id} : label retiré ; ses seuils appris ne s'appliquent plus.")
        for label_id in sorted(set(before) & set(now)):
            old, new = before[label_id], now[label_id]
            if old["family"] != new["family"]:
                if not any(line.startswith(f"{label_id} :") for line in lines):
                    lines.append(
                        f"{label_id} : passé de {old['family']} à {new['family']}, traité comme"
                        " un nouveau label."
                    )
                continue
            if old["name"] != new["name"]:
                lines.append(f"{label_id} : nom modifié, tout ce qui est appris est gardé.")
            if old["threshold"] != new["threshold"]:
                lines.append(
                    f"{label_id} : seuil par défaut {old['threshold']} → {new['threshold']},"
                    " seuils appris recalculés."
                )
            if old["description"] != new["description"] and not any(
                line.startswith(f"{label_id} :") and "description" in line for line in lines
            ):
                lines.append(f"{label_id} : description modifiée, mails renotés par Jev.")
        if previous.get("types") != current["types"]:
            added = sorted(set(current["types"]) - set(previous.get("types", [])))
            removed = sorted(set(previous.get("types", [])) - set(current["types"]))
            detail = ", ".join([f"+{t}" for t in added] + [f"-{t}" for t in removed]) or "ordre"
            lines.append(
                f"types modifiés ({detail}) : profils de tous les mails redemandés à Jev, puis"
                " seuils de type recalculés."
            )
        old_pairs = {tuple(p) for p in previous.get("forbidden_pairs", [])}
        new_pairs = {tuple(p) for p in current["forbidden_pairs"]}
        for a, b in sorted(old_pairs ^ new_pairs):
            db.reset_pair(a, b)
            state = "interdite" if (a, b) in new_pairs else "n'est plus interdite"
            lines.append(f"paire {a} + {b} {state} : ses exceptions apprises repartent de zéro.")
        if previous.get("fractions") != current["fractions"]:
            lines.append("règles des types modifiées : seuils de type recalculés.")
        if previous.get("jev") != current["jev"]:
            lines.append(
                "version de Jev, des consignes ou du nettoyage changée : toutes les questions"
                " sont redemandées (mails corrigés d'abord), puis les seuils recalculés."
            )

    db.set_state(SNAPSHOT_STATE, json.dumps(current, sort_keys=True))
    for line in lines:
        log.info("Nouvelle version : %s", line)
    return lines
