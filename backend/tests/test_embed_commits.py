import json
import os
from pathlib import Path

import pytest

from app.llm.embedding_provider import FakeEmbedder
from ingestion import embed_commits as job
from ingestion.embed_commits import (
    MAX_TEXT_CHARS,
    CommitRow,
    plan_work,
    run,
    summary_from_llm_data,
    text_to_embed,
)

MODEL = "openai/text-embedding-3-small"


def row(id, llm_data=None, model=None, has=False):
    return CommitRow(id, llm_data, model, has)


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


def test_text_to_embed_is_the_summary_with_emails_hidden():
    assert text_to_embed(summary("Lets  dev.name+git@corp.example.com\nlog in")) == "Lets [email] log in"


def test_text_to_embed_caps_length():
    assert len(text_to_embed(summary("word " * 2000))) == MAX_TEXT_CHARS


@pytest.mark.parametrize("raw", [None, "", "not json", json.dumps({"task": "x"})])
def test_text_to_embed_without_a_summary_is_none(raw):
    assert text_to_embed(raw) is None


# --- Deciding what needs work ---------------------------------------------------------

def test_plan_embeds_summaries_and_skips_the_rest():
    rows = [
        row(1, llm_data=summary("Adds caching")),                               # new summary
        row(2, llm_data=summary("Adds caching"), model=MODEL, has=True),        # current: skip
        row(3, llm_data=summary("Adds caching"), model="old/model", has=True),  # model changed
        row(4),                                                                 # no summary yet
        row(5, llm_data="not json"),                                            # no usable summary
    ]
    plan = plan_work(rows, MODEL)
    assert [(w.commit_id, w.text) for w in plan.work] == [(1, "Adds caching"), (3, "Adds caching")]
    assert (plan.up_to_date, plan.no_summary) == (1, 2)


def test_plan_redo_and_limit():
    rows = [row(i, llm_data=summary(f"Change {i}"), model=MODEL, has=True) for i in range(1, 6)]
    assert plan_work(rows, MODEL).work == []
    assert [w.commit_id for w in plan_work(rows, MODEL, redo=True, limit=2).work] == [1, 2]


def test_redo_still_skips_commits_without_a_summary():
    rows = [row(1, model=MODEL, has=True), row(2, llm_data=summary("Adds caching"), model=MODEL, has=True)]
    plan = plan_work(rows, MODEL, redo=True)
    assert [w.commit_id for w in plan.work] == [2] and plan.no_summary == 1


# --- Running it (fake database functions, fake embedder) ------------------------------

class FakeTable:
    def __init__(self, rows):
        self.rows = {r.id: r for r in rows}
        self.saves = []

    def fetch(self):
        return list(self.rows.values())

    def save(self, updates):
        self.saves.append(updates)
        for vector, model, commit_id in updates:
            old = self.rows[commit_id]
            self.rows[commit_id] = CommitRow(old.id, old.llm_data, model, True)


def test_run_embeds_in_batches_and_second_run_has_nothing_to_do():
    table = FakeTable([row(i, llm_data=summary(f"Change {i}")) for i in range(1, 6)])
    lines = []
    run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, batch_size=2, out=lines.append)
    assert [len(batch) for batch in table.saves] == [2, 2, 1]
    vector, model, commit_id = table.saves[0][0]
    assert (len(vector), model, commit_id) == (8, MODEL, 1)
    assert "Done: 5 commits embedded" in lines[-1]

    lines.clear()
    plan = run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, out=lines.append)
    assert plan.work == [] and plan.up_to_date == 5
    assert lines[-1] == "Nothing to do."


def test_run_reports_commits_waiting_for_a_summary():
    table = FakeTable([row(1), row(2, llm_data=summary("Adds caching"))])
    lines = []
    run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, out=lines.append)
    assert "waiting for a summary: 1 (run enrich.py first)" in lines[1]
    assert [commit_id for _, _, commit_id in table.saves[0]] == [2]


def test_dry_run_never_embeds_or_saves():
    table = FakeTable([row(1, llm_data=summary("Adds caching")), row(2, llm_data=summary("Fixes retries"))])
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

SCHEMA = Path(__file__).resolve().parents[1] / "ingestion" / "schema.sql"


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
                "SELECT sha, embedding_model, array_length(embedding, 1) FROM commits ORDER BY sha"
            ).fetchall()
            assert stored == [("a" * 40, None, None), ("b" * 40, "fake", 8)]
            assert run(fetch, save, FakeEmbedder(dimensions=8), model="fake", out=lambda line: None).work == []
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
