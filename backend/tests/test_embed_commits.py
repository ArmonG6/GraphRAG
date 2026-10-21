import json
import os
from pathlib import Path

import pytest

from app.llm.embedding_provider import FakeEmbedder
from ingestion import embed_commits as job
from ingestion.embed_commits import (
    MAX_TEXT_CHARS,
    CommitRow,
    choose_text,
    clean_message,
    plan_work,
    run,
    summary_from_llm_data,
)

MODEL = "openai/text-embedding-3-small"


def row(id, message="Fix retry backoff", llm_data=None, model=None, source=None, has=False):
    return CommitRow(id, message, llm_data, model, source, has)


def summary(text):
    return json.dumps({"summary": text, "task": "retries", "category": "bugfix"})


# --- Picking the text -----------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (summary("  Retries upstream calls  "), "Retries upstream calls"),
    (json.dumps({"task": "x"}), None),          # JSON without a summary
    (json.dumps({"summary": "   "}), None),     # blank summary
    (json.dumps(["not", "a", "dict"]), None),
    ("not json at all", None),
    (None, None),
    ("", None),
])
def test_summary_from_llm_data(raw, expected):
    assert summary_from_llm_data(raw) == expected


def test_clean_message_drops_trailers_and_collapses_whitespace():
    message = ("Update sponsor tagline\n\nMatches the new positioning.\n\n"
               "Co-Authored-By: Claude <noreply@anthropic.com>\nSigned-off-by: Dev <dev@example.com>\n")
    assert clean_message(message) == "Update sponsor tagline Matches the new positioning."


def test_clean_message_hides_emails_anywhere_in_the_text():
    assert clean_message("Fix login, thanks dev.name+git@corp.example.com!") == "Fix login, thanks [email]!"


def test_clean_message_caps_length():
    assert len(clean_message("word " * 2000)) == MAX_TEXT_CHARS


def test_choose_text_prefers_summary_then_message():
    assert choose_text("Fix bug", summary("Fixes the retry loop")) == ("summary", "Fixes the retry loop")
    assert choose_text("Fix bug", None) == ("message", "Fix bug")
    assert choose_text("Fix bug", "garbage") == ("message", "Fix bug")
    assert choose_text("  \n Signed-off-by: A <a@b.c>\n", None) is None


# --- Deciding what needs work ---------------------------------------------------------

def test_plan_skips_up_to_date_and_picks_the_rest():
    rows = [
        row(1),                                                              # never embedded
        row(2, model=MODEL, source="message", has=True),                     # current: skip
        row(3, llm_data=summary("Adds caching"), model=MODEL, source="message", has=True),  # summary arrived
        row(4, model="old/model", source="message", has=True),               # model changed
        row(5, message="   "),                                               # nothing to embed
        row(6, llm_data=summary("Adds caching"), model=MODEL, source="summary", has=True),  # current: skip
    ]
    plan = plan_work(rows, MODEL)
    assert [(w.commit_id, w.source) for w in plan.work] == [(1, "message"), (3, "summary"), (4, "message")]
    assert (plan.up_to_date, plan.no_text) == (2, 1)


def test_plan_redo_and_limit():
    rows = [row(i, model=MODEL, source="message", has=True) for i in range(1, 6)]
    assert plan_work(rows, MODEL).work == []
    assert [w.commit_id for w in plan_work(rows, MODEL, redo=True, limit=2).work] == [1, 2]


def test_plan_with_garbage_llm_data_does_not_re_embed_forever():
    # llm_data that is not JSON keeps the message as the source, so the commit stays up to date
    rows = [row(1, llm_data="not json", model=MODEL, source="message", has=True)]
    assert plan_work(rows, MODEL).work == []


# --- Running it (fake database functions, fake embedder) ------------------------------

class FakeTable:
    def __init__(self, rows):
        self.rows = {r.id: r for r in rows}
        self.saves = []

    def fetch(self):
        return list(self.rows.values())

    def save(self, updates):
        self.saves.append(updates)
        for vector, model, source, commit_id in updates:
            old = self.rows[commit_id]
            self.rows[commit_id] = CommitRow(old.id, old.message, old.llm_data, model, source, True)


def test_run_embeds_in_batches_and_second_run_has_nothing_to_do():
    table = FakeTable([row(i, message=f"commit {i}") for i in range(1, 6)])
    lines = []
    run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, batch_size=2, out=lines.append)
    assert [len(batch) for batch in table.saves] == [2, 2, 1]
    vector, model, source, commit_id = table.saves[0][0]
    assert (len(vector), model, source, commit_id) == (8, MODEL, "message", 1)
    assert "Done: 5 commits embedded" in lines[-1]

    lines.clear()
    plan = run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, out=lines.append)
    assert plan.work == [] and plan.up_to_date == 5
    assert lines[-1] == "Nothing to do."


def test_dry_run_never_embeds_or_saves():
    table = FakeTable([row(1), row(2)])
    lines = []
    run(table.fetch, table.save, None, model=MODEL, dry_run=True, out=lines.append)
    assert table.saves == []
    assert lines[-1].startswith("Dry run: about")


def test_main_refuses_fake_vectors_and_missing_database(monkeypatch, capsys):
    monkeypatch.setattr(job, "load_local_env", lambda: False)
    monkeypatch.delenv("PG_DSN", raising=False)
    monkeypatch.setenv("EMBEDDING_PROVIDER", "fake")
    assert job.main([]) == 2
    assert "Refusing to store fake vectors" in capsys.readouterr().err
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openrouter")
    assert job.main(["--dry-run"]) == 2
    assert "PG_DSN is not set" in capsys.readouterr().err


# --- Optional: against a real, THROWAWAY Postgres database ------------------------------

SCHEMA = Path(__file__).resolve().parents[2] / "repo ingestion" / "schema.sql"


@pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1" or not os.environ.get("PG_DSN"),
                    reason="needs Postgres; set RUN_DB_TESTS=1 and PG_DSN (a throwaway database is used)")
def test_against_a_throwaway_postgres_database():
    import psycopg

    dsn = os.environ["PG_DSN"]
    admin_dsn, scratch = dsn.rsplit("/", 1)[0] + "/postgres", "rag_db_embed_test"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
        admin.execute(f"CREATE DATABASE {scratch}")
    try:
        with psycopg.connect(dsn.rsplit("/", 1)[0] + f"/{scratch}", autocommit=True) as conn:
            conn.execute(SCHEMA.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO users (id, login) VALUES (1, 'owner')")
            conn.execute("INSERT INTO repositories (id, owner_id, name, full_name) VALUES (1, 1, 'r', 'owner/r')")
            conn.execute("""INSERT INTO commits (repository_id, sha, message, llm_data) VALUES
                (1, repeat('a', 40), 'Add retry backoff', NULL),
                (1, repeat('b', 40), 'Add cache', %s)""", (summary("Adds an LRU cache"),))
            fetch, save = job.postgres_io(conn)
            run(fetch, save, FakeEmbedder(dimensions=8), model="fake", out=lambda line: None)
            stored = conn.execute(
                "SELECT sha, embedding_source, embedding_model, array_length(embedding, 1) FROM commits ORDER BY sha"
            ).fetchall()
            assert stored == [("a" * 40, "message", "fake", 8), ("b" * 40, "summary", "fake", 8)]
            assert run(fetch, save, FakeEmbedder(dimensions=8), model="fake", out=lambda line: None).work == []
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
