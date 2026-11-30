"""Expéditeur d'un mail (spec v2, « Ce qu'est un expéditeur »).

Pour apprendre, le programme regroupe les mails par expéditeur. Ce module ne fait que lire et
nettoyer l'en-tête `From` :

- **domaine principal**, trouvé avec la Public Suffix List (Mozilla, licence MPL 2.0), embarquée
  dans le paquet (`data/public_suffix_list.dat`) : `notifications.impots.gouv.fr` donne
  `impots.gouv.fr`, car `gouv.fr` est un suffixe public. Seule la partie ICANN de la liste est
  utilisée : la partie « privée » (hébergeurs, `github.io`…) découperait des domaines d'envoi
  sans rien apporter au tri. Aucun téléchargement pendant un passage : la liste se met à jour
  avec une nouvelle version du programme (README) ;
- **adresse nettoyée** : minuscules, sans ce qui suit un `+`, et les longues suites aléatoires
  remplacées par `*` (`bounce-48213@` devient `bounce-*@`). Pour une messagerie grand public
  (`gmail.com`…), seule la partie `+…` est retirée : chaque adresse y est une personne ;
- **nom affiché nettoyé** : minuscules, sans ponctuation ni emoji, sans les ajouts « via … ».

Ce qui forme un expéditeur pour l'apprentissage (domaine, adresse ou nom affiché, et les
messageries grand public) est décidé ailleurs, à partir de ces trois valeurs.
"""

from __future__ import annotations

import contextlib
import re
import unicodedata
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.utils import getaddresses
from functools import cache
from importlib import resources

PSL_FILE = "public_suffix_list.dat"

DEFAULT_CONSUMER_DOMAINS: tuple[str, ...] = (
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "outlook.fr",
    "hotmail.com",
    "hotmail.fr",
    "live.com",
    "live.fr",
    "msn.com",
    "yahoo.com",
    "yahoo.fr",
    "icloud.com",
    "me.com",
    "mac.com",
    "proton.me",
    "protonmail.com",
    "pm.me",
    "orange.fr",
    "wanadoo.fr",
    "free.fr",
    "sfr.fr",
    "laposte.net",
    "gmx.fr",
    "gmx.com",
    "aol.com",
)
"""Messageries grand public par défaut (réglables : `learning.consumer_domains`)."""

_RANDOM_SEPARATORS = re.compile(r"([._\-=])")
_VIA = re.compile(r"\(?\s*\bvia\b.*$")


@dataclass(frozen=True)
class Sender:
    address: str
    """Adresse nettoyée (`bounce-*@exemple.fr`) ; chaîne vide si l'en-tête n'en a pas."""
    name: str
    """Nom affiché nettoyé ; chaîne vide s'il n'y en a pas."""
    domain: str
    """Domaine principal (`impots.gouv.fr`) ; chaîne vide sans adresse."""


# ------------------------------------------------------------ Public Suffix List


@dataclass(frozen=True)
class _Rules:
    exact: frozenset[str]
    wildcard: frozenset[str]
    """Suffixe sous `*.` : `*.ck` est rangé comme `ck`."""
    exception: frozenset[str]
    version: str


@cache
def _rules() -> _Rules:
    text = resources.files("mailsort.data").joinpath(PSL_FILE).read_text(encoding="utf-8")
    exact: set[str] = set()
    wildcard: set[str] = set()
    exception: set[str] = set()
    version = ""
    in_icann = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("// VERSION:"):
            version = line.removeprefix("// VERSION:").strip()
        if line == "// ===BEGIN ICANN DOMAINS===":
            in_icann = True
            continue
        if line == "// ===END ICANN DOMAINS===":
            break
        if not in_icann or not line or line.startswith("//"):
            continue
        rule = line.split()[0].casefold()
        if rule.startswith("!"):
            exception.add(_to_ascii(rule[1:]))
        elif rule.startswith("*."):
            wildcard.add(_to_ascii(rule[2:]))
        else:
            exact.add(_to_ascii(rule))
    return _Rules(frozenset(exact), frozenset(wildcard), frozenset(exception), version)


def psl_version() -> str:
    """Version de la liste embarquée, par exemple « 2026-11-29_08-21-45_UTC »."""
    return _rules().version


def _to_ascii(domain: str) -> str:
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return domain


def registrable_domain(host: str) -> str:
    """Domaine principal d'un nom d'hôte : le suffixe public le plus long, plus un niveau.

    Un nom qui est lui-même un suffixe public, ou qui ne correspond à aucune règle connue, est
    rendu tel quel (après nettoyage) : le regroupement se fait alors sur lui.
    """
    host = _to_ascii(host.strip().strip(".").casefold())
    if not host or host.startswith("[") or re.fullmatch(r"[\d.]+", host):
        return host  # adresse IP : rien à regrouper
    labels = host.split(".")
    rules = _rules()
    suffix_len = 0
    for i in range(len(labels)):
        candidate = ".".join(labels[i:])
        if candidate in rules.exception:
            suffix_len = len(labels) - i - 1
            break
        parent = ".".join(labels[i + 1 :])
        if candidate in rules.exact or (i + 1 <= len(labels) - 1 and parent in rules.wildcard):
            suffix_len = len(labels) - i
            break
    if suffix_len == 0:
        # Aucune règle : la règle implicite « * » fait du dernier label le suffixe public.
        suffix_len = 1
    if suffix_len >= len(labels):
        return host
    return ".".join(labels[-(suffix_len + 1) :])


# ------------------------------------------------------------------ nettoyage


def _is_random(token: str) -> bool:
    """Suite qui change d'un mail à l'autre : numéro de rebond, jeton de suivi…"""
    if not token.isalnum():
        return False
    digits = sum(c.isdigit() for c in token)
    letters = len(token) - digits
    if digits == len(token):
        return len(token) >= 4
    if len(token) >= 16:
        return True
    return len(token) >= 8 and digits >= 2 and letters >= 1


def clean_address(address: str, consumer_domains: frozenset[str] | None = None) -> str:
    """Adresse nettoyée, ou chaîne vide si ce n'est pas une adresse."""
    address = address.strip().strip("<>").casefold()
    local, at, domain = address.rpartition("@")
    if not at or not local or not domain:
        return ""
    domain = _to_ascii(domain.strip("."))
    local = local.split("+", 1)[0]
    consumer = (
        consumer_domains if consumer_domains is not None else frozenset(DEFAULT_CONSUMER_DOMAINS)
    )
    if domain not in consumer:
        parts = _RANDOM_SEPARATORS.split(local)
        local = "".join("*" if _is_random(part) else part for part in parts)
        local = re.sub(r"\*(?:[._\-=]\*)+", "*", local)
    return f"{local}@{domain}" if local else ""


def clean_name(name: str) -> str:
    """Nom affiché nettoyé : minuscules, lettres et chiffres seulement, sans « via … »."""
    with contextlib.suppress(UnicodeError, ValueError, LookupError):
        name = str(make_header(decode_header(name)))
    name = unicodedata.normalize("NFC", name).casefold()
    name = _VIA.sub("", name)
    kept = [c if unicodedata.category(c)[0] in ("L", "N") else " " for c in name]
    return " ".join("".join(kept).split())


def parse_from(header: str | None, consumer_domains: frozenset[str] | None = None) -> Sender:
    """Expéditeur nettoyé à partir de l'en-tête `From` (le premier, s'il y en a plusieurs)."""
    if not header:
        return Sender("", "", "")
    if "@" not in str(header):
        return Sender("", clean_name(str(header)), "")  # un nom seul, sans adresse
    parsed = [(n, a) for n, a in getaddresses([str(header)]) if a or n]
    if not parsed:
        return Sender("", "", "")
    raw_name, raw_address = parsed[0]
    address = clean_address(raw_address, consumer_domains)
    name = clean_name(raw_name)
    domain = registrable_domain(address.rpartition("@")[2]) if address else ""
    return Sender(address, name, domain)
