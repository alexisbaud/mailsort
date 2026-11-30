import pytest

FIXED_NOW = 1795512600 + 86_400
"""Un jour après `internalDate` des mails de test (1795512600000 ms)."""


@pytest.fixture(autouse=True)
def _isolate_from_local_files(monkeypatch, tmp_path):
    """Les tests ne lisent jamais le vrai .env, credentials.json, token.json ni la vraie base :
    sans cette isolation, un test pourrait ouvrir le navigateur pour une autorisation Google
    ou appeler les vrais services."""
    monkeypatch.setattr("mailsort.cli.load_dotenv", lambda *args, **kwargs: False)
    for name in (
        "TYPESAFE_API_KEY",
        "JEV_MODEL",
        "TYPESAFE_BASE_URL",
        "MAILSORT_USER_EMAILS",
        "MAILSORT_MONITOR_DIR",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET_FILE", str(secrets / "credentials.json"))
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(secrets / "token.json"))
    monkeypatch.setenv("MAILSORT_DB", str(tmp_path / "mailsort.db"))
    monkeypatch.setenv("MAILSORT_LOG_DIR", str(tmp_path / "logs"))
    # Les nouvelles tentatives Gmail n'attendent pas pendant les tests.
    monkeypatch.setattr("mailsort.gmail._sleep", lambda seconds: None)
    # Heure figée : un jour après la date Gmail des mails de test (`gmail_message`), pour que
    # la règle d'âge de ✉️ To Reply ne dépende pas du jour où les tests tournent.
    monkeypatch.setattr("mailsort.sorter._now", lambda: FIXED_NOW)
