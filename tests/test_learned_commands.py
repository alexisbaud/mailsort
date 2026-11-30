"""Commandes de la v2 (plan J3, 3.6.2) : `learned ignore` et `unignore`, `corrections
--summary`."""

from test_cli import _real_setup, runner
from test_runner import PAY

from mailsort.cli import app, sender_level


def test_sender_level():
    assert sender_level("Exemple.FR") == ("exemple.fr", "domain")
    assert sender_level("info@exemple.fr") == ("info@exemple.fr", "address")
    assert sender_level("info@exemple.fr|Service client") == (
        "info@exemple.fr|service client",
        "name",
    )


def test_ignore_then_unignore_a_sender(monkeypatch, tmp_path):
    service, _, args = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    service.set_labels("m1", PAY)  # Banking retiré : seuil appris pour example.com
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    assert "example.com" in runner.invoke(app, ["learned", "thresholds", *args]).output

    result = runner.invoke(app, ["learned", "ignore", "example.com", *args])
    assert result.exit_code == 0, result.output
    assert "ignoré" in result.output
    assert "déjà ignoré" in runner.invoke(app, ["learned", "ignore", "example.com", *args]).output
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    thresholds = runner.invoke(app, ["learned", "thresholds", *args]).output
    assert "example.com" not in thresholds
    # Sa correction reste verrouillée sur le mail.
    assert service.names_on("m1") == {PAY}

    result = runner.invoke(app, ["learned", "unignore", "example.com", *args])
    assert "réintégré" in result.output
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    assert "example.com" in runner.invoke(app, ["learned", "thresholds", *args]).output
    assert "n'était pas" in runner.invoke(app, ["learned", "unignore", "x.fr", *args]).output


def test_corrections_summary(monkeypatch, tmp_path):
    service, _, args = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    service.set_labels("m1", PAY)
    service.messages_by_id["m2"]["labelIds"].append("TRASH")
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    result = runner.invoke(app, ["corrections", "--summary", *args])
    assert result.exit_code == 0, result.output
    assert "2 correction(s) en vigueur" in result.output
    banking = next(line for line in result.output.splitlines() if "Banking" in line)
    deletable = next(line for line in result.output.splitlines() if "🗑️ Deletable " in line)
    assert banking.split()[-4:] == ["1", "0", "1", "0"]
    assert deletable.split()[-4:] == ["1", "0", "0", "1"]


def test_eval_without_compare_only_measures_corrections(monkeypatch, tmp_path):
    service, _, args = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    service.set_labels("m1", PAY)
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    result = runner.invoke(app, ["eval", *args])
    assert result.exit_code == 0, result.output
    assert "face à" not in result.output
    assert "Accord avec tes corrections : 1 correction(s)" in result.output


def test_dry_run_announces_the_sender_catch_up(monkeypatch, tmp_path):
    import os

    from mailsort.db import Database

    _, _, args = _real_setup(monkeypatch, tmp_path)
    assert runner.invoke(app, ["run", *args]).exit_code == 0
    with Database.open(os.environ["MAILSORT_DB"]) as db, db.transaction():
        db._conn.execute("DELETE FROM senders")  # base d'avant la v2
    result = runner.invoke(app, ["run", "--dry-run", "--yes", *args])
    assert result.exit_code == 0, result.output
    assert "Rattrapage des expéditeurs : 2 mail(s) à relire" in result.output
    again = runner.invoke(app, ["run", "--dry-run", "--yes", *args])
    assert "Rattrapage" not in again.output
