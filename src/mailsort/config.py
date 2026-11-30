"""Chargement, validation et empreintes de `labels.yaml`.

Le programme s'arrête sans rien toucher si le fichier est invalide : `load_config` lève alors
`ConfigError` avec la liste complète des erreurs trouvées.

Deux sortes d'empreintes permettent de savoir ce qu'il faut refaire après une modification :

- l'empreinte de **question** (nom et description) : si elle change, la question est reposée à
  Jev. Les types forment une seule question à choix, donc ils partagent une seule empreinte
  (`TYPE_QUESTION`), qui couvre aussi la description de « None of the above » ;
- l'empreinte des **règles** (seuils, `enabled`, `never_with`, `protects_from`) : si elle change,
  les règles sont recalculées à partir des probabilités enregistrées, sans appeler Jev.
"""

from __future__ import annotations

import hashlib
import json
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from mailsort.senders import DEFAULT_CONSUMER_DOMAINS

Family = Literal["type", "domain", "action", "cleanup", "system"]
YesNoFamily = Literal["domain", "action", "cleanup"]
FAMILIES: tuple[str, ...] = ("type", "domain", "action", "cleanup", "system")
YES_NO_FAMILIES = frozenset({"domain", "action", "cleanup"})

REVIEW_LABEL_ID = "to_review"
REPLY_LABEL_ID = "to_reply"
"""Label retiré dès que le dernier message du fil vient de l'utilisateur (règle 6)."""
DELETABLE_LABEL_ID = "deletable"
"""Label qu'une mise à la corbeille accepte (spec v2, « Suppressions et 🗑️ Deletable »)."""
TYPE_QUESTION = "@types"
"""Clé de l'empreinte partagée par tous les types (un `id` de label ne peut pas contenir `@`)."""
SECONDARY_TYPE_QUESTION = "@types:secondary"
"""Second passage des types ; il dépend de la réponse au choix de type et partage son empreinte."""

Probability = Annotated[float, Field(ge=0, le=1)]


class ConfigError(Exception):
    """`labels.yaml` est illisible ou invalide."""

    def __init__(self, errors: list[str], path: str | Path | None = None):
        self.errors = errors
        name = path if path is not None else "labels.yaml"
        details = "\n".join(f"  - {e}" for e in errors)
        super().__init__(f"{name} invalide ({len(errors)} erreur(s)) :\n{details}")


def _normalize_text(value: str) -> str:
    """Réduit les blancs : reformater une description dans le YAML ne change pas l'empreinte."""
    return " ".join(value.split())


class _Strict(BaseModel):
    # `extra="forbid"` : une faute de frappe dans un nom de champ est une erreur, pas un oubli.
    model_config = ConfigDict(extra="forbid", frozen=True)


class TypeSettings(_Strict):
    primary_min: Probability
    primary_pair_sum: Probability
    """Le gagnant est aussi posé si, avec le type suivant, il atteint cette somme."""
    secondary_trigger: Probability
    secondary_min: Probability
    none_description: str = Field(min_length=1)

    @field_validator("none_description")
    @classmethod
    def _normalize(cls, value: str) -> str:
        return _normalize_text(value)


class Visibility(_Strict):
    label_list: Literal["show", "show_if_unread", "hide"]
    message_list: Literal["show", "hide"]


class UserSettings(_Strict):
    full_name: str = Field(min_length=1)
    """Nom de l'utilisateur, donné à Jev en tête de chaque mail."""

    @field_validator("full_name")
    @classmethod
    def _normalize(cls, value: str) -> str:
        return _normalize_text(value)


class Settings(_Strict):
    types: TypeSettings
    user: UserSettings | None = None
    yes_no_min: Probability
    yes_no_min_by_family: dict[YesNoFamily, Probability] = Field(default_factory=dict)
    """Seuil oui/non d'une famille, à la place de `yes_no_min`."""
    doubt_min: Probability
    reply_max_age_days: int = Field(14, ge=1)
    """✉️ To Reply n'est jamais posé sur un mail plus vieux, au moment où il serait posé."""
    parents: dict[Family, str]
    visibility: dict[Family, Visibility]


class Limits(_Strict):
    """Plafonds de coût et de volume (spec v2.1, correction 7). Les réglages de Claude ne
    servent qu'avec l'apprentissage (spec v2)."""

    jev_mails_per_pass: int = Field(2000, ge=1)
    """Mails envoyés à Jev par passage ; au-delà, le reste attend le passage suivant."""
    jev_monthly_budget_usd: float = Field(5, ge=0)
    """Budget Jev du mois calendaire (heure de Paris), pour le travail de fond."""
    new_mails_hard_cap_multiplier: float = Field(3, ge=1)
    """Les nouveaux mails ne s'arrêtent qu'à ce multiple du budget Jev."""
    claude_monthly_budget_usd: float = Field(10, ge=0)
    claude_dossier_max_mails: int = Field(40, ge=1)
    claude_dossier_max_tokens_per_mail: int = Field(1500, ge=1)
    corrections_max_mb: float = Field(50, gt=0)
    """Place prise par les corrections, texte compris, au-delà de laquelle les plus anciennes
    qui ne servent plus sont supprimées."""


class Learning(_Strict):
    """Réglages de l'apprentissage (spec v2). Section facultative de `labels.yaml`."""

    margin: float = Field(0.02, ge=0, le=0.2)
    """Écart entre une note corrigée et le seuil appris."""
    min: Probability = 0.30
    """Borne basse d'un seuil appris."""
    max: Probability = 0.95
    """Borne haute d'un seuil appris."""
    deletion_max_age_days: int = Field(90, ge=1)
    """Une mise à la corbeille ne compte que pour un mail reçu depuis moins longtemps."""
    deletions_per_pass: int = Field(100, ge=0)
    """Au-delà, les suppressions d'un même passage ne comptent pas (« grand ménage »)."""
    mass_correction_threshold: int = Field(50, ge=1)
    """Au-delà de ce nombre de corrections sur un même label en un passage, toutes celles de ce
    passage sur ce label sont mises en quarantaine (v2.1, correction 10)."""
    neighbor_max_distance: Probability = 0.15
    """Distance de profil au-delà de laquelle un mail corrigé n'est plus « proche »."""
    consumer_domains: tuple[str, ...] = DEFAULT_CONSUMER_DOMAINS
    """Messageries grand public : chaque adresse complète y est un expéditeur à part."""

    @field_validator("consumer_domains")
    @classmethod
    def _lower(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted({d.strip().casefold() for d in value if d.strip()}))


class ClaudeSettings(_Strict):
    """Dossiers Claude (spec v2, « Incohérences répétées »). Section facultative de
    `labels.yaml`."""

    min_senders: int = Field(2, ge=2)
    """Expéditeurs incohérents sur un même label à partir desquels un dossier s'ouvre."""
    note_only_min_corrections: int = Field(4, ge=2)
    """Corrections qui se croisent chez un expéditeur seul pour un dossier « note seulement »."""
    days_between_calls: int = Field(7, ge=0)
    """Délai entre deux appels à Claude pour un même label ; un dossier attend dans la file."""
    max_impact_ratio: float = Field(0.10, gt=0, le=1)
    """Une proposition change les labels de moins de cette part des mails non corrigés…"""
    max_impact_mails: int = Field(100, ge=1)
    """… et de moins de ce nombre de mails."""
    down_after_failures: int = Field(3, ge=1)
    """Échecs d'affilée de l'appel à Claude avant l'alerte `claude-down`."""


class Label(_Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1)
    family: Family
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    enabled: bool = True
    threshold: Probability | None = None
    never_with: tuple[str, ...] = ()
    protects_from: tuple[str, ...] = ()
    description: str = ""

    @field_validator("description")
    @classmethod
    def _normalize(cls, value: str) -> str:
        return _normalize_text(value)

    @field_validator("name")
    @classmethod
    def _no_slash(cls, value: str) -> str:
        if "/" in value:
            raise ValueError("ne doit pas contenir « / » (Gmail en ferait un sous-label)")
        return value.strip()

    @property
    def is_yes_no(self) -> bool:
        return self.family in YES_NO_FAMILIES


class Config(_Strict):
    settings: Settings
    limits: Limits = Field(default_factory=Limits)
    learning: Learning = Field(default_factory=Learning)
    claude: ClaudeSettings = Field(default_factory=ClaudeSettings)
    labels: tuple[Label, ...]

    # ------------------------------------------------------------------ accès

    @cached_property
    def by_id(self) -> dict[str, Label]:
        return {label.id: label for label in self.labels}

    @property
    def types(self) -> list[Label]:
        """Types évalués (activés), dans l'ordre du fichier."""
        return [lb for lb in self.labels if lb.family == "type" and lb.enabled]

    @property
    def yes_no_labels(self) -> list[Label]:
        """Labels posés par une question oui/non (activés), dans l'ordre du fichier."""
        return [lb for lb in self.labels if lb.is_yes_no and lb.enabled]

    def threshold_for(self, label: Label) -> float:
        """Seuil oui/non effectif : celui du label, sinon celui de sa famille
        (`yes_no_min_by_family`), sinon `yes_no_min`."""
        if label.threshold is not None:
            return label.threshold
        return self.settings.yes_no_min_by_family.get(label.family, self.settings.yes_no_min)

    def default_threshold(self, label: Label) -> float:
        """Seuil par défaut d'un label, point de départ des seuils appris (spec v2) : celui de la
        pose directe pour un type, le seuil oui/non effectif sinon."""
        if label.family == "type":
            return self.settings.types.primary_min
        return self.threshold_for(label)

    def full_name(self, label: Label) -> str:
        """Nom complet du label dans Gmail, par exemple « 01-Types/💳 Payments »."""
        return f"{self.settings.parents[label.family]}/{label.name}"

    # -------------------------------------------------------------- empreintes

    def question_fingerprints(self) -> dict[str, str]:
        """Empreinte de chaque question posée à Jev.

        Clés : `TYPE_QUESTION` pour le choix de type, puis l'`id` de chaque label oui/non activé.
        """
        fingerprints = {}
        if self.types:
            fingerprints[TYPE_QUESTION] = _hash(
                {
                    "none": self.settings.types.none_description,
                    "options": [[t.id, t.name, t.description] for t in self.types],
                }
            )
        for label in self.yes_no_labels:
            fingerprints[label.id] = _hash([label.id, label.name, label.description])
        return fingerprints

    def rules_fingerprint(self) -> str:
        """Empreinte de tout ce qui sert aux règles de décision, sans les questions."""
        settings = self.settings
        return _hash(
            {
                "types": [
                    settings.types.primary_min,
                    settings.types.primary_pair_sum,
                    settings.types.secondary_trigger,
                    settings.types.secondary_min,
                ],
                "yes_no_min": settings.yes_no_min,
                "yes_no_min_by_family": dict(sorted(settings.yes_no_min_by_family.items())),
                "doubt_min": settings.doubt_min,
                "reply_max_age_days": settings.reply_max_age_days,
                "labels": [
                    [
                        lb.id,
                        lb.family,
                        lb.enabled,
                        lb.threshold,
                        sorted(lb.never_with),
                        sorted(lb.protects_from),
                    ]
                    for lb in self.labels
                ],
            }
        )

    # -------------------------------------------------------------- cohérence

    def consistency_errors(self) -> list[str]:
        """Erreurs que le schéma seul ne peut pas voir (liens entre labels, seuils)."""
        errors: list[str] = []
        settings = self.settings

        if settings.doubt_min >= settings.yes_no_min:
            errors.append(
                f"settings : doubt_min ({settings.doubt_min}) doit être inférieur "
                f"à yes_no_min ({settings.yes_no_min})"
            )
        for family, value in settings.yes_no_min_by_family.items():
            if value <= settings.doubt_min:
                errors.append(
                    f"settings.yes_no_min_by_family.{family} ({value}) doit être supérieur "
                    f"à doubt_min ({settings.doubt_min})"
                )
        if settings.types.primary_pair_sum < settings.types.primary_min:
            errors.append(
                f"settings.types : primary_pair_sum ({settings.types.primary_pair_sum}) doit être "
                f"au moins égal à primary_min ({settings.types.primary_min})"
            )

        used_families = {lb.family for lb in self.labels}
        for family in sorted(used_families - set(settings.parents)):
            errors.append(f"settings.parents : aucun parent pour la famille « {family} »")
        for family in sorted(used_families - set(settings.visibility)):
            errors.append(f"settings.visibility : aucune visibilité pour la famille « {family} »")

        seen_ids: set[str] = set()
        seen_names: dict[str, str] = {}
        for label in self.labels:
            where = f"label « {label.id} »"

            if label.id in seen_ids:
                errors.append(f"{where} : id en double")
            seen_ids.add(label.id)

            if label.family in settings.parents:
                full = self.full_name(label).casefold()
                if full in seen_names and seen_names[full] != label.id:
                    errors.append(
                        f"{where} : même nom Gmail que « {seen_names[full]} » "
                        f"({self.full_name(label)})"
                    )
                seen_names.setdefault(full, label.id)

            if label.family != "system" and not label.description:
                errors.append(f"{where} : description manquante (c'est le texte envoyé à Jev)")

            if label.threshold is not None:
                if not label.is_yes_no:
                    errors.append(
                        f"{where} : threshold n'a de sens que pour un label oui/non "
                        f"(famille domain, action ou cleanup), pas pour « {label.family} »"
                    )
                elif label.threshold <= settings.doubt_min:
                    errors.append(
                        f"{where} : threshold ({label.threshold}) doit être supérieur "
                        f"à doubt_min ({settings.doubt_min})"
                    )

            if label.never_with and label.family != "type":
                errors.append(f"{where} : never_with n'est permis que sur un type")
            for target in label.never_with:
                errors.extend(self._target_errors(label, "never_with", target, must_be_type=True))

            for target in label.protects_from:
                errors.extend(self._target_errors(label, "protects_from", target))

        review = self.by_id.get(REVIEW_LABEL_ID)
        if review is None:
            errors.append(f"label « {REVIEW_LABEL_ID} » manquant (posé par le code)")
        elif review.family != "system":
            errors.append(f"label « {REVIEW_LABEL_ID} » : la famille doit être « system »")

        return errors

    def _target_errors(
        self, label: Label, field: str, target: str, *, must_be_type: bool = False
    ) -> list[str]:
        where = f"label « {label.id} »"
        if target == label.id:
            return [f"{where} : {field} vise le label lui-même"]
        other = self.by_id.get(target)
        if other is None:
            return [f"{where} : {field} vise un label inexistant « {target} »"]
        if must_be_type and other.family != "type":
            return [f"{where} : {field} vise « {target} », qui n'est pas un type"]
        return []


def _hash(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _line_of(node: yaml.Node | None, loc: list[Any]) -> int | None:
    """Ligne (à partir de 1) de l'élément du YAML désigné par `loc`, ou de son parent le plus
    proche qui existe (pour un champ manquant)."""
    if node is None:
        return None
    line = node.start_mark.line
    for part in loc:
        child = None
        if isinstance(node, yaml.MappingNode):
            pair = next(((k, v) for k, v in node.value if k.value == str(part)), None)
            if pair is not None:
                child, line = pair[1], pair[0].start_mark.line  # ligne de la clé
        elif (
            isinstance(node, yaml.SequenceNode) and isinstance(part, int) and part < len(node.value)
        ):
            child = node.value[part]
            line = child.start_mark.line
        if child is None:
            break
        node = child
    return line + 1


def _format_validation_error(
    error: ValidationError, raw: Any, tree: yaml.Node | None = None
) -> list[str]:
    """Traduit les erreurs Pydantic en lignes lisibles, en nommant le label concerné et la
    ligne du fichier."""
    lines = []
    for item in error.errors():
        loc = list(item["loc"])
        if len(loc) >= 2 and loc[0] == "labels" and isinstance(loc[1], int):
            index = loc[1]
            label_id = None
            if isinstance(raw, dict) and isinstance(raw.get("labels"), list):
                entry = raw["labels"][index] if index < len(raw["labels"]) else None
                if isinstance(entry, dict):
                    label_id = entry.get("id")
            head = f"label « {label_id} »" if label_id else f"labels[{index}]"
            rest = ".".join(str(part) for part in loc[2:])
            where = f"{head}.{rest}" if rest else head
        else:
            where = ".".join(str(part) for part in loc) or "fichier"
        line = _line_of(tree, loc)
        suffix = f" (ligne {line})" if line is not None else ""
        lines.append(f"{where} : {item['msg']}{suffix}")
    return lines


def load_config(path: str | Path) -> Config:
    """Lit et valide `labels.yaml`. Lève `ConfigError` avec toutes les erreurs trouvées."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        raw = yaml.safe_load(text)
        tree = yaml.compose(text)
    except FileNotFoundError as exc:
        raise ConfigError([f"fichier introuvable : {path}"], path) from exc
    except yaml.YAMLError as exc:
        raise ConfigError([f"YAML illisible : {exc}"], path) from exc

    if not isinstance(raw, dict):
        raise ConfigError(["le fichier doit contenir les clés « settings » et « labels »"], path)

    try:
        config = Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc, raw, tree), path) from exc

    errors = config.consistency_errors()
    if errors:
        raise ConfigError(errors, path)
    return config
