"""Lecture de Gmail et corrections fiables (spec v2.1, corrections 1 à 6 et 9 ; plan J2, 2.2)."""

import json

import pytest
from fake_gmail import gmail_message, http_error
from test_runner import (
    BANKING,
    CONFIG,
    FAMILY,
    MAIL_DATE,
    PAY,
    REPLY,
    config_with,
    jev_client,
    mailbox,
    sort,
)

from mailsort.addresses import UserAddresses, normalize
from mailsort.db import Database
from mailsort.gmail import Gmail, GmailError, GmailQuotaError
from mailsort.sorter import Runner


@pytest.fixture
def db(tmp_path):
    database = Database.open(tmp_path / "mailsort.db")
    yield database
    database.close()


def trash(service, message_id):
    """Alexis met un mail à la corbeille."""
    service.messages_by_id[message_id]["labelIds"].append("TRASH")


# ======================================================= correction 9 : deux photos


def test_incomplete_photo_concludes_nothing(db, monkeypatch):
    """Une liste qui échoue en cours de route : le passage s'arrête sans rien conclure ni
    écrire, puis le suivant voit le geste une seule fois."""
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)  # Alexis retire Banking

    original = Gmail.list_messages

    def broken(self, query=None, limit=None, *, label_ids=None, include_spam_trash=False):
        if label_ids and label_ids[0] == service.label_id(PAY):
            raise GmailError("Gmail indisponible après 8 tentatives")
        yield from original(
            self, query, limit, label_ids=label_ids, include_spam_trash=include_spam_trash
        )

    monkeypatch.setattr(Gmail, "list_messages", broken)
    service.calls.clear()
    with pytest.raises(GmailError):
        sort(service, db)
    assert service.count("messages.modify") == 0
    assert db.locks("m1") == {}
    assert db.corrections_by_label() == {}
    assert db.trash_photo() is not None  # celle du premier passage, inchangée

    monkeypatch.setattr(Gmail, "list_messages", original)
    _, report, _ = sort(service, db)
    assert report.corrections == [("m1", "banking", "removed")]


def test_trash_photo_is_kept_and_compared(db):
    service = mailbox()
    _, report, _ = sort(service, db)
    assert report.trashed is None  # premier passage : point de départ
    assert db.trash_photo() == set()

    trash(service, "m2")
    _, report, _ = sort(service, db)
    assert report.trashed == 1
    assert db.trash_photo() == {"m2"}
    # Corbeille : rien n'est conclu avant l'apprentissage (v2), ses labels ne bougent pas.
    assert report.corrections == []
    assert service.names_on("m2") == {"01-Types/📣 Marketing", "02-Actions/🗑️ Deletable"}

    _, report, _ = sort(service, db)
    assert report.trashed == 0


def test_trash_wins_over_labels(db):
    """Un mail à la corbeille qui porte encore un label du programme : pas une correction,
    même si Alexis a retiré un label juste avant."""
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)
    trash(service, "m1")
    _, report, _ = sort(service, db)
    assert report.corrections == []
    assert db.locks("m1") == {}


def test_stopped_run_keeps_previous_trash_photo(db):
    service = mailbox()
    sort(service, db)
    trash(service, "m2")
    service.flaky["messages.get"] = [
        http_error(403, "Quota exceeded: Queries per day", reason="dailyLimitExceeded")
    ]
    service.messages_by_id["m5"] = gmail_message("m5", "t5", Subject="Facture")
    # Le texte du mail mis à la corbeille est lu dès la préparation (apprentissage, v2) : le
    # quota épuisé arrête le passage avant tout tri.
    with pytest.raises(GmailQuotaError):
        sort(service, db)
    assert db.trash_photo() == set()
    assert db.active_trash_correction("m2") is None
    # Quota revenu : la suppression est vue (une seule fois) au passage suivant.
    _, report, _ = sort(service, db)
    assert report.deletions == 1 and db.active_trash_correction("m2") is not None


def test_message_deleted_for_good_keeps_its_corrections(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)
    sort(service, db)
    del service.messages_by_id["m1"]
    _, report, _ = sort(service, db)
    assert report.corrections == []
    assert [c.message_id for c in db.corrections_by_label()["banking"]] == ["m1"]


def test_photo_costs_lists_only(db):
    service = mailbox()
    sort(service, db)
    service.calls.clear()
    sort(service, db)
    assert service.count("messages.get") == 0
    assert service.count("threads.get") == 0
    # Tous les mails, chaque label géré (dont To Review), la corbeille, le spam (mails
    # supprimés pour de bon, v2), les envoyés : des listes seulement, une page chacune ici.
    assert service.count("messages.list") == 1 + len(CONFIG.labels) + 3


# ================================================ correction 1 : l'intention d'abord


def test_crash_after_gmail_before_confirmation(db, monkeypatch):
    service = mailbox()
    calls = {"n": 0}
    original = Database.confirm_intents

    def crash_once(self, message_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt  # arrêt brutal juste après l'écriture dans Gmail
        original(self, message_id)

    monkeypatch.setattr(Database, "confirm_intents", crash_once)
    with pytest.raises(KeyboardInterrupt):
        sort(service, db)
    assert service.names_on("m1") == {PAY, BANKING}
    assert "m1" in db.pending_intents()

    _, report, _ = sort(service, db)
    assert report.reconciled == 1
    assert report.corrections == []
    assert db.applied_labels("m1") == {"payments", "banking"}
    assert db.pending_intents() == {}


def test_interrupted_removal_is_not_a_correction(db, tmp_path):
    """Le programme voulait retirer un label (seuil relevé) et s'est arrêté avant Gmail."""
    service = mailbox()
    sort(service, db)

    def stricter(raw):
        next(lb for lb in raw["labels"] if lb["id"] == "banking")["threshold"] = 0.95

    config = config_with(tmp_path, stricter)
    service.modify_errors["m1"] = http_error(500, "backend error")
    _, report, _ = sort(service, db, config=config)
    assert report.errors
    assert db.pending_intents() == {"m1": [("banking", "remove")]}
    assert BANKING in service.names_on("m1")

    del service.modify_errors["m1"]
    _, report, _ = sort(service, db, config=config)
    assert report.reconciled == 1
    assert report.corrections == []
    assert service.names_on("m1") == {PAY}
    assert db.locks("m1") == {}


def test_old_sync_pending_is_resynced_once(db):
    """Ancien indicateur sync_pending (migration v3) : tout le mail est remis d'accord avec
    Gmail, sans aucune correction."""
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)  # l'écriture interrompue n'avait posé que Payments
    with db.transaction():
        db.add_intents("m1", resync=True)
    _, report, _ = sort(service, db)
    assert report.reconciled == 1
    assert report.corrections == []
    assert service.names_on("m1") == {PAY, BANKING}  # reposé normalement ensuite


def test_intent_on_message_out_of_scope_is_checked_alone(db):
    service = mailbox()
    sort(service, db)
    with db.transaction():
        db.add_intents("m4", add=["work"])
    client = jev_client()
    runner = Runner(Gmail(service), client, db, CONFIG)
    runner.prepare(None, 1)  # seul m1 est dans le périmètre
    assert ("messages.get", {"userId": "me", "id": "m4", "format": "minimal"}) in service.calls
    assert db.pending_intents() == {}
    assert "work" not in db.applied_labels("m4")


# ================================== correction 2 : labels supprimés ou renommés


def test_deleted_label_is_reposted_on_its_mails_including_locked(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m3", FAMILY, REPLY, PAY)  # Alexis ajoute Payments au dîner
    service.set_labels("m4", PAY)  # … et tranche To Review
    sort(service, db)
    service.set_labels("m1", BANKING)  # Alexis retire Payments de la facture
    sort(service, db)
    assert db.locks("m1") == {"payments": False}

    service.labels().delete(userId="me", id=service.label_id(PAY)).execute()
    _, report, _ = sort(service, db)
    assert report.sync.recreated == ["payments"]
    assert report.reposted["payments"] == 2  # m3 et m4, verrouillés « présent »
    assert PAY in service.names_on("m3") and PAY in service.names_on("m4")
    assert PAY not in service.names_on("m1")  # verrouillé « absent » : jamais reposé
    assert report.corrections == []
    assert report.cancelled == []


def test_repost_interrupted_is_resumed(db):
    service = mailbox()
    sort(service, db)
    service.labels().delete(userId="me", id=service.label_id(PAY)).execute()
    service.modify_errors["m1"] = http_error(400, "Invalid request")
    with pytest.raises(GmailError):
        sort(service, db)
    del service.modify_errors["m1"]
    _, report, _ = sort(service, db)
    assert report.sync.recreated == []  # le label existe déjà : reprise grâce à l'état
    assert report.reposted["payments"] == 1
    assert report.corrections == []
    assert PAY in service.names_on("m1")


def test_label_renamed_in_gmail_gets_its_name_back(db):
    service = mailbox()
    sort(service, db)
    gmail_id = service.label_id(PAY)
    service.user_labels[gmail_id] = "Factures perso"
    _, report, _ = sort(service, db)
    assert service.user_labels[gmail_id] == PAY
    assert report.sync.renamed == [("Factures perso", PAY)]
    assert report.corrections == []


def test_label_recreated_by_hand_is_adopted(db):
    service = mailbox()
    sort(service, db)
    service.labels().delete(userId="me", id=service.label_id(PAY)).execute()
    service.labels().create(userId="me", body={"name": PAY}).execute()  # recréé à la main
    adopted = service.label_id(PAY)
    _, report, _ = sort(service, db)
    assert report.sync.adopted == ["payments"]
    assert service.label_id(PAY) == adopted
    assert PAY in service.names_on("m1")
    assert report.corrections == []


# ============================================================ correction 3 : To Reply


def replied(service, thread_id, *, before=False, sender_header=None):
    """Alexis répond dans le fil (après le mail, ou avant avec `before`)."""
    date = MAIL_DATE - 1000 if before else MAIL_DATE + 1000
    message = {"labelIds": ["SENT"], "internalDate": str(date)}
    if sender_header:
        message = {
            "labelIds": ["INBOX"],
            "internalDate": str(date),
            "payload": {"headers": [{"name": "From", "value": sender_header}]},
        }
    service.threads_by_id[thread_id]["messages"].append(message)


def test_removing_to_reply_after_replying_is_not_a_refusal(db):
    service = mailbox()
    sort(service, db)
    replied(service, "t3")
    service.set_labels("m3", FAMILY)  # Alexis répond puis retire To Reply lui-même
    _, report, _ = sort(service, db)
    assert report.corrections == []
    assert report.answered == 1
    assert db.locks("m3") == {}


def test_removing_to_reply_without_replying_is_a_refusal(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m3", FAMILY)
    _, report, _ = sort(service, db)
    assert report.corrections == [("m3", "to_reply", "removed")]
    assert db.locks("m3") == {"to_reply": False}


def test_reply_before_the_mail_does_not_count(db):
    service = mailbox()
    replied(service, "t3", before=True)
    sort(service, db)
    assert REPLY in service.names_on("m3")
    service.set_labels("m3", FAMILY)
    _, report, _ = sort(service, db)
    assert report.corrections == [("m3", "to_reply", "removed")]


def test_program_removes_to_reply_after_a_reply_without_correction(db):
    service = mailbox()
    sort(service, db)
    replied(service, "t3")
    _, report, _ = sort(service, db)
    assert service.names_on("m3") == {FAMILY}
    assert report.removed["to_reply"] == 1
    assert report.answered == 1
    assert report.corrections == []
    assert db.locks("m3") == {}


def test_to_reply_never_posed_on_old_mail(db, monkeypatch):
    monkeypatch.setattr("mailsort.sorter._now", lambda: MAIL_DATE / 1000 + 15 * 86_400)
    service = mailbox()
    sort(service, db)
    assert service.names_on("m3") == {FAMILY}


def test_to_reply_posed_on_mail_younger_than_the_limit(db, monkeypatch):
    monkeypatch.setattr("mailsort.sorter._now", lambda: MAIL_DATE / 1000 + 13 * 86_400)
    service = mailbox()
    sort(service, db)
    assert REPLY in service.names_on("m3")


def test_to_reply_added_by_hand_on_old_mail_is_kept(db, monkeypatch):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY, BANKING, REPLY)  # Alexis : « à répondre »
    monkeypatch.setattr("mailsort.sorter._now", lambda: MAIL_DATE / 1000 + 200 * 86_400)
    sort(service, db)
    _, report, _ = sort(service, db)
    assert REPLY in service.names_on("m1")


def test_to_reply_is_kept_when_rules_change(db, tmp_path, monkeypatch):
    service = mailbox()
    sort(service, db)

    def stricter(raw):
        next(lb for lb in raw["labels"] if lb["id"] == "to_reply")["threshold"] = 0.99

    # Même vieux, et même si le seuil ne le poserait plus : il reste.
    monkeypatch.setattr("mailsort.sorter._now", lambda: MAIL_DATE / 1000 + 200 * 86_400)
    _, report, _ = sort(service, db, config=config_with(tmp_path, stricter))
    assert REPLY in service.names_on("m3")
    assert report.removed["to_reply"] == 0


def test_reply_from_another_own_address_counts(db, monkeypatch):
    monkeypatch.setenv("MAILSORT_USER_EMAILS", "")
    service = mailbox()
    service.messages_by_id["m6"] = gmail_message(
        "m6", "t3", Subject="Re: Dîner", From="Alexis <alexis.pro@exemple.fr>"
    )
    replied(service, "t3", sender_header="Alexis <alexis.pro@exemple.fr>")
    addresses = ["alexis.pro@exemple.fr"]
    sort(service, db, user_addresses=addresses)  # le fil est reconnu au passage suivant
    _, report, _ = sort(service, db, user_addresses=addresses)
    assert REPLY not in service.names_on("m3")
    assert report.corrections == []


def test_to_reply_added_by_hand_then_removed_after_reply_keeps_acceptance(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY, BANKING, REPLY)  # Alexis : « à répondre »
    sort(service, db)
    replied(service, "t1")
    _, report, _ = sort(service, db)
    assert REPLY in service.names_on("m1")  # verrouillé : le programme n'y touche pas
    service.set_labels("m1", PAY, BANKING)  # répondu, il le retire
    _, report, _ = sort(service, db)
    assert report.corrections == [] and report.cancelled == []
    assert db.locks("m1") == {}
    (accepted,) = db.corrections_by_label()["to_reply"]
    assert accepted.action == "added"


# ======================================================= correction 4 : tes adresses


@pytest.mark.parametrize(
    ("address", "header", "expected"),
    [
        ("alexis@exemple.fr", "Alexis <ALEXIS@Exemple.FR>", True),
        ("prenom.nom+x@gmail.com", "<prenomnom@gmail.com>", True),
        ("prenomnom@gmail.com", "P <pre.nom.nom+news@googlemail.com>", True),
        ("prenom.nom@exemple.fr", "prenomnom@exemple.fr", False),  # points gardés hors Gmail
        ("alexis@exemple.fr", "alexis+x@exemple.fr", False),
        ("alexis@exemple.fr", None, False),
    ],
)
def test_address_forms(address, header, expected):
    assert UserAddresses([address]).is_user(header) is expected


def test_normalize_rejects_non_addresses():
    assert normalize("pas une adresse") == ""
    assert normalize("A.B+c@GMail.com") == "ab@gmail.com"


def test_mail_from_own_address_is_never_sorted(db):
    service = mailbox()
    service.messages_by_id["m5"] = gmail_message(
        "m5", "t5", Subject="Facture", From="Moi <Prenom.Nom+test@gmail.com>"
    )
    _, report, fake = sort(service, db, user_addresses=["prenomnom@gmail.com"])
    assert report.own == 1
    assert service.names_on("m5") == set()
    assert len(fake.requests) == 4  # les 4 autres mails seulement : m5 n'est pas envoyé à Jev
    assert db.get_message("m5").from_user is True
    service.calls.clear()
    _, report, _ = sort(service, db, user_addresses=["prenomnom@gmail.com"])
    assert report.own == 1
    assert service.count("messages.get") == 0  # jamais relu


def test_already_sorted_own_mail_keeps_its_labels_untouched(db):
    """D5 : un mail déjà trié, reconnu ensuite comme venant d'Alexis, garde ses labels et le
    programme n'y touche plus, même si Alexis les change."""
    service = mailbox()
    sort(service, db)
    service.messages_by_id["m1"]["payload"]["headers"] = [
        {"name": "From", "value": "Alexis <alexis.pro@exemple.fr>"}
    ]
    addresses = ["alexis.pro@exemple.fr"]
    _, report, _ = sort(service, db, user_addresses=addresses)
    assert report.own == 1
    assert service.names_on("m1") == {PAY, BANKING}
    service.set_labels("m1", PAY)
    _, report, _ = sort(service, db, user_addresses=addresses)
    assert report.corrections == []
    assert service.names_on("m1") == {PAY}


def test_from_header_is_read_once_per_known_mail(db):
    service = mailbox()
    sort(service, db)  # mails nouveaux : vérifiés à la lecture
    assert db.get_message("m1").from_user is False
    with db.transaction():
        db.reset_from_user()
    service.calls.clear()
    sort(service, db)
    metadata = [
        k for n, k in service.calls if n == "messages.get" and k.get("format") == "metadata"
    ]
    assert len(metadata) == 4
    service.calls.clear()
    sort(service, db)
    assert service.count("messages.get") == 0


def test_new_address_triggers_a_new_check(db):
    service = mailbox()
    sort(service, db)
    service.calls.clear()
    sort(service, db, user_addresses=["autre@exemple.fr"])
    assert service.count("messages.get") == 4


# ======================================================== correction 5 : geste annulé


def test_remove_then_readd_cancels_the_refusal(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)
    sort(service, db)
    service.set_labels("m1", PAY, BANKING)
    _, report, _ = sort(service, db)
    assert report.cancelled == [("m1", "banking")]
    assert report.corrections == []
    assert db.locks("m1") == {}
    assert db.corrections_by_label() == {}
    assert db.applied_labels("m1") == {"payments", "banking"}  # de nouveau au programme


def test_add_then_remove_cancels_the_acceptance(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY, BANKING, FAMILY)
    sort(service, db)
    service.set_labels("m1", PAY, BANKING)
    _, report, _ = sort(service, db)
    assert report.cancelled == [("m1", "family_friends")]
    assert db.locks("m1") == {}
    assert db.corrections_by_label() == {}
    assert service.names_on("m1") == {PAY, BANKING}


def test_cancelled_gesture_can_be_made_again(db):
    service = mailbox()
    sort(service, db)
    for _ in range(2):
        service.set_labels("m1", PAY)
        sort(service, db)
        service.set_labels("m1", PAY, BANKING)
        sort(service, db)
    service.set_labels("m1", PAY)
    _, report, _ = sort(service, db)
    assert report.corrections == [("m1", "banking", "removed")]
    assert len(db.corrections_by_label()["banking"]) == 1


def test_label_present_before_first_processing_is_locked_not_learned(db):
    service = mailbox()
    sort(service, db)
    new = gmail_message("m5", "t5", Subject="Promo")
    new["labelIds"] = ["INBOX", service.label_id(PAY)]
    service.messages_by_id["m5"] = new
    _, report, _ = sort(service, db)
    assert db.locks("m5") == {"payments": True}
    assert report.corrections == []
    assert "payments" not in db.corrections_by_label()


# ===================================================== correction 6 : texte gardé


def test_correction_keeps_the_text_sent_to_jev(db):
    service = mailbox()
    _, _, fake = sort(service, db)
    sent = next(r["state"] for r in fake.requests if r["state"]["subject"] == "Facture")
    service.set_labels("m1", PAY)
    sort(service, db)
    (correction,) = db.corrections_by_label()["banking"]
    assert correction.has_text
    assert correction.rule == "direct"
    assert correction.types_fingerprint
    correction_id = db._conn.execute("SELECT id FROM corrections").fetchone()[0]
    # Le mail tel qu'envoyé à Jev (Jev y ajoute seulement le nom d'Alexis, tiré de la config).
    kept = json.loads(db.correction_text(correction_id))
    assert kept == {k: v for k, v in sent.items() if k != "user"}
    assert db.corrections_size() > 0


def test_cancel_erases_the_text(db):
    service = mailbox()
    sort(service, db)
    service.set_labels("m1", PAY)
    sort(service, db)
    service.set_labels("m1", PAY, BANKING)
    sort(service, db)
    assert db.corrections_size() == 0


def test_rule_of_each_label_is_recorded(db):
    service = mailbox()
    sort(service, db)
    assert db.applied_rules("m1") == {"payments": "direct", "banking": "direct"}
    assert db.applied_rules("m4") == {"to_review": "direct"}
