"""Plafonds de coût (spec v2.1, correction 7).

Chaque appel à Jev est compté en dollars dans la base, par mois calendaire à l'heure de Paris
(le 1er à 0 h 30 à Paris, c'est déjà le nouveau mois, même si c'est encore le mois précédent en
UTC). Le budget est compté par base : les passages à blanc du Mac, sur leur propre base, ne
comptent pas dans celui du VPS.

- **Plafond par passage** (`limits.jev_mails_per_pass`) : au-delà, les mails restants attendent
  le passage suivant.
- **Nouveaux mails** : toujours prioritaires, jusqu'à `new_mails_hard_cap_multiplier` fois le
  budget Jev. Au-delà, ils attendent le mois suivant (alerte `jev-hard-cap`, urgente).
- **Travail de fond** (nouvelle notation après un changement de description, retri complet) :
  arrêté dès que le budget Jev du mois est atteint, repris le mois suivant là où il en était
  (alerte `jev-budget`, importante).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from mailsort.config import Limits

PARIS = ZoneInfo("Europe/Paris")

MONTHS_FR = (
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)


def month_key(timestamp: float) -> str:
    """Mois calendaire à l'heure de Paris : « 2026-11 »."""
    return datetime.fromtimestamp(timestamp, PARIS).strftime("%Y-%m")


def month_name(key: str) -> str:
    year, month = key.split("-")
    return f"{MONTHS_FR[int(month) - 1]} {year}"


@dataclass(frozen=True)
class MonthSpend:
    month: str
    jev_new: float = 0.0
    jev_background: float = 0.0
    claude: float = 0.0

    @property
    def jev(self) -> float:
        return self.jev_new + self.jev_background

    def budget_reached(self, limits: Limits) -> bool:
        """Budget Jev du mois atteint : le travail de fond s'arrête."""
        return self.jev >= limits.jev_monthly_budget_usd

    def hard_cap_reached(self, limits: Limits) -> bool:
        """Plafond de sécurité atteint : même les nouveaux mails attendent le mois suivant."""
        return self.jev >= limits.jev_monthly_budget_usd * limits.new_mails_hard_cap_multiplier

    def describe(self, limits: Limits) -> str:
        cap = limits.jev_monthly_budget_usd * limits.new_mails_hard_cap_multiplier
        return (
            f"Jev {self.jev:.2f} $ sur {limits.jev_monthly_budget_usd:g} $ "
            f"(nouveaux mails {self.jev_new:.2f} $, travail de fond {self.jev_background:.2f} $ ; "
            f"plafond de sécurité {cap:g} $) · Claude {self.claude:.2f} $ sur "
            f"{limits.claude_monthly_budget_usd:g} $"
        )
