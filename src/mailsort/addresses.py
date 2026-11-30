"""Adresses d'Alexis (v2.1, correction 4).

Elles viennent de `MAILSORT_USER_EMAILS` (dans `.env`, jamais dans le dépôt, qui est public),
plus l'adresse du compte Gmail, ajoutée automatiquement. Un mail envoyé depuis l'une d'elles
n'est jamais trié, ni envoyé à Jev, ni appris ; une réponse depuis l'une d'elles compte comme
une réponse d'Alexis (✉️ To Reply).

Comparaison : sans tenir compte des majuscules ; pour une adresse Gmail, sans les points et sans
ce qui suit un `+` (`prenom.nom+x@gmail.com` est `prenomnom@gmail.com`).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from email.utils import getaddresses

GMAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})


def normalize(address: str) -> str:
    """Forme comparable d'une adresse ; chaîne vide si ce n'est pas une adresse."""
    address = address.strip().casefold()
    local, at, domain = address.rpartition("@")
    if not at or not local or not domain:
        return ""
    if domain in GMAIL_DOMAINS:
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


class UserAddresses:
    def __init__(self, addresses: Iterable[str]):
        self._raw = sorted({a.strip() for a in addresses if a.strip()})
        self._normalized = frozenset(n for n in map(normalize, self._raw) if n)

    @property
    def raw(self) -> list[str]:
        return list(self._raw)

    def __bool__(self) -> bool:
        return bool(self._normalized)

    def is_user(self, header: str | None) -> bool:
        """Vrai si l'en-tête (`From`, par exemple « Alexis <a@b.fr> ») désigne Alexis."""
        if not header:
            return False
        return any(
            normalize(address) in self._normalized
            for _, address in getaddresses([str(header)])
            if address
        )

    def fingerprint(self) -> str:
        """Change quand la liste change : les mails déjà vérifiés le sont alors de nouveau."""
        raw = "\n".join(sorted(self._normalized))
        return hashlib.sha256(raw.encode()).hexdigest()[:16]
