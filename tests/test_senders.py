"""Expéditeur d'un mail : domaine principal, adresse et nom affiché nettoyés (plan J3, 3.1.2)."""

import re

import pytest

from mailsort.senders import (
    Sender,
    clean_address,
    clean_name,
    parse_from,
    psl_version,
    registrable_domain,
)


@pytest.mark.parametrize(
    ("host", "domain"),
    [
        ("impots.gouv.fr", "impots.gouv.fr"),  # gouv.fr est un suffixe public
        ("notifications.impots.gouv.fr", "impots.gouv.fr"),
        ("mail.notify.cloudflare.com", "cloudflare.com"),
        ("email.apple.com", "apple.com"),
        ("a.b.co.uk", "b.co.uk"),
        ("x.y.ck", "x.y.ck"),  # règle « *.ck »
        ("www.ck", "www.ck"),  # exception « !www.ck »
        ("EXEMPLE.FR.", "exemple.fr"),
        ("gouv.fr", "gouv.fr"),  # un suffixe public seul reste tel quel
        ("intranet", "intranet"),
        ("192.168.1.10", "192.168.1.10"),
        ("münchen.de", "xn--mnchen-3ya.de"),
    ],
)
def test_registrable_domain(host, domain):
    assert registrable_domain(host) == domain


def test_only_the_icann_part_of_the_list_is_used():
    # « github.io » est dans la partie privée : il ne découpe pas le domaine.
    assert registrable_domain("alexis.github.io") == "github.io"


def test_list_version_is_known():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_.*", psl_version())


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("bounce-48213@mail.exemple.fr", "bounce-*@mail.exemple.fr"),
        ("reply+AB12CD34@exemple.fr", "reply@exemple.fr"),
        ("invoice+statements+acct_1AbCdEfGh@stripe.com", "invoice@stripe.com"),
        ("n-1234567890abcdef@exemple.com", "n-*@exemple.com"),
        ("a1b2c3d4e5f6@exemple.fr", "*@exemple.fr"),
        ("NoReply@GitHub.com", "noreply@github.com"),
        ("user123@exemple.fr", "user123@exemple.fr"),  # trop court pour être aléatoire
        ("ne-pas-repondre@notif.ameli.fr", "ne-pas-repondre@notif.ameli.fr"),
        ("pas une adresse", ""),
    ],
)
def test_clean_address(raw, clean):
    assert clean_address(raw) == clean


def test_consumer_addresses_keep_their_local_part():
    """Messagerie grand public : chaque adresse est une personne, rien n'est remplacé."""
    assert clean_address("q7k2z9w4r@gmail.com") == "q7k2z9w4r@gmail.com"
    assert clean_address("Prenom.Nom+promo@GMAIL.com") == "prenom.nom@gmail.com"
    assert clean_address("q7k2z9w4r@exemple.fr", frozenset()) == "*@exemple.fr"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ('"Alexandre Andurand (via Google Drive)"', "alexandre andurand"),
        ("Felix Lablanche via Slack", "felix lablanche"),
        ("Équipe RH de Kymono", "équipe rh de kymono"),
        ("🎁 Pangram — Pangram!", "pangram pangram"),
        ("=?utf-8?q?Caf=C3=A9_de_Flore?=", "café de flore"),
        ("Anthropic, PBC", "anthropic pbc"),
        ("Silvia Rossi", "silvia rossi"),  # « via » seulement comme mot entier
        ("", ""),
    ],
)
def test_clean_name(raw, clean):
    assert clean_name(raw) == clean


def test_parse_from():
    assert parse_from('"Votre Assurance Maladie" <ne-pas-repondre@notif.ameli.fr>') == Sender(
        "ne-pas-repondre@notif.ameli.fr", "votre assurance maladie", "ameli.fr"
    )
    assert parse_from("no-reply@impots.gouv.fr") == Sender(
        "no-reply@impots.gouv.fr", "", "impots.gouv.fr"
    )
    assert parse_from(None) == Sender("", "", "")
    assert parse_from("Sans adresse") == Sender("", "sans adresse", "")
