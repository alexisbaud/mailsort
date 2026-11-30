"""Versions apprises des labels : descriptions proposées par Claude et notes par expéditeur
(spec v2, « Notes par expéditeur et question envoyée à Jev » ; plan J3, 3.5.3 et 3.5.4).

La base est la seule source de vérité. Une description apprise remplace celle de
`labels.yaml` tant que la description d'Alexis sur laquelle elle s'appuie n'a pas changé ; une
note s'ajoute à la question posée à Jev pour les seuls mails de son expéditeur, avec sa propre
empreinte : quand elle change, seuls ces mails sont réinterrogés.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mailsort.config import TYPE_QUESTION, Config, Label
from mailsort.db import Database, LearnedVersion
from mailsort.learning import domain_key, name_key
from mailsort.senders import Sender


def _hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()[:16]


def base_fingerprint(label: Label) -> str:
    """Empreinte de la description d'Alexis (`labels.yaml`) sur laquelle s'appuie une version
    apprise : si elle change, la description apprise est abandonnée (sa version l'emporte)."""
    return _hash([label.id, label.description])


def sender_keys(sender: Sender | None, consumer_domains: Iterable[str]) -> list[str]:
    """Clés d'un expéditeur, de la plus fine à la plus large : nom affiché, adresse, domaine
    (mêmes clés que les seuils appris)."""
    if sender is None:
        return []
    keys = []
    if sender.address and sender.name:
        keys.append(name_key(sender))
    if sender.address:
        keys.append(sender.address)
    domain = domain_key(sender, consumer_domains)
    if domain and domain not in keys:
        keys.append(domain)
    return keys


def with_descriptions(config: Config, descriptions: Mapping[str, str]) -> Config:
    """La configuration avec les descriptions données à la place de celles de `labels.yaml`."""
    if not descriptions:
        return config
    labels = tuple(
        label.model_copy(update={"description": descriptions[label.id]})
        if label.id in descriptions
        else label
        for label in config.labels
    )
    return Config(
        settings=config.settings,
        limits=config.limits,
        learning=config.learning,
        claude=config.claude,
        labels=labels,
    )


@dataclass(frozen=True)
class Learned:
    """Ce qui est appris pour les questions posées à Jev."""

    descriptions: dict[str, str] = field(default_factory=dict)
    """Label → description apprise, seulement si elle s'appuie sur la description actuelle."""
    notes: dict[str, dict[str, str]] = field(default_factory=dict)
    """Label → clé d'expéditeur → note."""
    versions: dict[str, LearnedVersion] = field(default_factory=dict)
    stale: tuple[str, ...] = ()
    """Labels dont la description apprise n'est plus appliquée (description d'Alexis changée)."""
    ignored: frozenset[str] = frozenset()
    consumer_domains: tuple[str, ...] = ()

    @classmethod
    def load(cls, db: Database, config: Config) -> Learned:
        versions = db.active_versions()
        descriptions: dict[str, str] = {}
        notes: dict[str, dict[str, str]] = {}
        stale = []
        for label_id, version in versions.items():
            label = config.by_id.get(label_id)
            if label is None or not label.enabled:
                continue
            if version.description:
                if version.base_fingerprint == base_fingerprint(label):
                    descriptions[label_id] = version.description
                elif version.description != label.description:
                    stale.append(label_id)
            if version.sender_notes:
                notes[label_id] = dict(version.sender_notes)
        return cls(
            descriptions=descriptions,
            notes=notes,
            versions=versions,
            stale=tuple(sorted(stale)),
            ignored=frozenset(db.ignored_senders()),
            consumer_domains=config.learning.consumer_domains,
        )

    def effective_config(self, config: Config) -> Config:
        return with_descriptions(config, self.descriptions)

    def notes_for(self, sender: Sender | None) -> dict[str, str]:
        """Label → note pour les mails de cet expéditeur (la clé la plus fine l'emporte). Un
        expéditeur ignoré (`mailsort learned ignore`) n'a aucune note."""
        keys = sender_keys(sender, self.consumer_domains)
        if not keys or any(k in self.ignored for k in keys):
            return {}
        found = {}
        for label_id, by_sender in self.notes.items():
            for key in keys:
                if key in by_sender:
                    found[label_id] = by_sender[key]
                    break
        return found


NO_LEARNED = Learned()


class QuestionFingerprints(Mapping[str, str]):
    """Empreintes des questions : celles de la configuration en vigueur (comme un dict), et
    celles d'un mail précis, qui tiennent compte des notes de son expéditeur."""

    def __init__(self, base: Mapping[str, str], config: Config, learned: Learned = NO_LEARNED):
        self._base = dict(base)
        self.config = config
        self.learned = learned

    def __getitem__(self, key: str) -> str:
        return self._base[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._base)

    def __len__(self) -> int:
        return len(self._base)

    def for_notes(self, notes: Mapping[str, str]) -> dict[str, str]:
        result = dict(self._base)
        if not notes:
            return result
        by_id = self.config.by_id
        type_notes = sorted(
            (label_id, note)
            for label_id, note in notes.items()
            if label_id in by_id and by_id[label_id].family == "type"
        )
        if type_notes and TYPE_QUESTION in result:
            result[TYPE_QUESTION] = _hash([result[TYPE_QUESTION], type_notes])
        for label_id, note in notes.items():
            if label_id in result:
                result[label_id] = _hash([result[label_id], note])
        return result

    def for_sender(self, sender: Sender | None) -> dict[str, str]:
        return self.for_notes(self.learned.notes_for(sender))


# ===================================================================== export


def export_yaml(db: Database, config: Config, path: Path) -> bool:
    """Écrit `labels.learned.yaml`, export lisible de la base (jamais relu par le programme).
    Renvoie True si le fichier a changé."""
    labels: dict[str, dict[str, object]] = {}
    for label_id, version in sorted(db.active_versions().items()):
        entry: dict[str, object] = {"version": version.version}
        if version.description:
            entry["description"] = version.description
            label = config.by_id.get(label_id)
            if label is not None and version.base_fingerprint != base_fingerprint(label):
                entry["status"] = "abandoned: labels.yaml changed"
        if version.sender_notes:
            entry["sender_notes"] = dict(sorted(version.sender_notes.items()))
        if len(entry) > 1:
            labels[label_id] = entry
    exported: dict[str, object] = {"labels": labels}
    pairs = sorted(db.pair_exceptions())
    if pairs:
        exported["allowed_pairs"] = [
            {"types": [a, b], "sender": "everywhere" if sender == "*" else sender}
            for a, b, sender in pairs
        ]
    text = (
        "# labels.learned.yaml — export lisible de la base, régénéré à chaque passage.\n"
        "# Le modifier ne sert à rien : la base est la seule source de vérité.\n"
        + yaml.safe_dump(exported, allow_unicode=True, sort_keys=False, width=100)
    )
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


def describe_notes(notes: Mapping[str, str]) -> list[str]:
    return [f"{sender} : {note}" for sender, note in sorted(notes.items())]
