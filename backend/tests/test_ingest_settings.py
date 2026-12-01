"""ingest.py and enrich.py take their database and keys from the terminal or backend/.env."""

import os

import pytest

from ingestion import enrich, ingest

SCRIPTS = pytest.mark.parametrize("script", [ingest, enrich], ids=["ingest", "enrich"])


@SCRIPTS
def test_connects_with_pg_dsn_and_otherwise_to_the_docker_postgres(script, monkeypatch):
    calls = []
    monkeypatch.setattr(script.psycopg2, "connect", lambda *args, **kwargs: calls.append((args, kwargs)))

    monkeypatch.setenv("PG_DSN", "postgresql://postgres:secret@localhost:5432/rag_db")
    script.connect()
    monkeypatch.delenv("PG_DSN")
    script.connect()

    # Both scripts pin the GitHub tables' schema, so an unqualified name never reaches the
    # jira schema (each schema has its own users table).
    public = {"options": "-c search_path=public"}
    assert calls == [
        (("postgresql://postgres:secret@localhost:5432/rag_db",), public),
        ((), {**public, **script.DB}),
    ]


@SCRIPTS
def test_the_env_file_fills_in_what_the_terminal_does_not_set(script, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("PG_DSN=postgresql://from-env-file/rag_db\nGITHUB_TOKEN=from-env-file\n")
    monkeypatch.setattr(script, "ENV_FILE", env_file)
    monkeypatch.setenv("GITHUB_TOKEN", "from-terminal")
    monkeypatch.setenv("PG_DSN", "unset-below")  # so monkeypatch restores PG_DSN after the test
    monkeypatch.delenv("PG_DSN")

    script.load_settings()

    assert os.environ["PG_DSN"] == "postgresql://from-env-file/rag_db"
    assert os.environ["GITHUB_TOKEN"] == "from-terminal"


def test_enrich_uses_its_own_key_first_then_the_openrouter_key(monkeypatch):
    monkeypatch.setenv("ENRICH_KEY", "sk-or-just-for-enrich")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-from-env-file")
    assert enrich.openrouter_key() == "sk-or-just-for-enrich"

    monkeypatch.delenv("ENRICH_KEY")
    assert enrich.openrouter_key() == "sk-or-from-env-file"

    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY in backend/.env"):
        enrich.make_llm()
