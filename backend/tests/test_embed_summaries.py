import json
import os
from pathlib import Path

import pytest

from app.llm.embedding_provider import FakeEmbedder
from ingestion import embed_summaries as job
from ingestion.embed_summaries import (
    COMMITS,
    MAX_TEXT_CHARS,
    PULL_REQUESTS,
    Row,
    plan_work,
    run,
    summary_from_llm_data,
    text_to_embed,
)

MODEL = "openai/text-embedding-3-small"


def row(id, llm_data=None, model=None, has=False):
    return Row(id, llm_data, model, has)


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
    assert [(w.row_id, w.text) for w in plan.work] == [(1, "Adds caching"), (3, "Adds caching")]
    assert (plan.up_to_date, plan.no_summary) == (1, 2)


def test_plan_redo_and_limit():
    rows = [row(i, llm_data=summary(f"Change {i}"), model=MODEL, has=True) for i in range(1, 6)]
    assert plan_work(rows, MODEL).work == []
    assert [w.row_id for w in plan_work(rows, MODEL, redo=True, limit=2).work] == [1, 2]


def test_redo_still_skips_commits_without_a_summary():
    rows = [row(1, model=MODEL, has=True), row(2, llm_data=summary("Adds caching"), model=MODEL, has=True)]
    plan = plan_work(rows, MODEL, redo=True)
    assert [w.row_id for w in plan.work] == [2] and plan.no_summary == 1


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
            self.rows[commit_id] = Row(old.id, old.llm_data, model, True)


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
    assert lines[-1] == "  Nothing to do."


def test_run_reports_commits_waiting_for_a_summary():
    table = FakeTable([row(1), row(2, llm_data=summary("Adds caching"))])
    lines = []
    run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, out=lines.append)
    assert lines[0] == "Commits: to embed: 1; already up to date: 0; waiting for a summary: 1 (run enrich.py first)"
    assert [commit_id for _, _, commit_id in table.saves[0]] == [2]


def test_dry_run_never_embeds_or_saves():
    table = FakeTable([row(1, llm_data=summary("Adds caching")), row(2, llm_data=summary("Fixes retries"))])
    lines = []
    run(table.fetch, table.save, None, model=MODEL, dry_run=True, out=lines.append)
    assert table.saves == []
    assert lines[-1].startswith("  Dry run: about")


def test_main_refuses_fake_vectors_and_missing_database(monkeypatch, capsys):
    monkeypatch.setattr(job, "load_local_env", lambda: False)
    monkeypatch.delenv("PG_DSN", raising=False)
    monkeypatch.setenv("EMBEDDING_PROVIDER", "fake")
    assert job.main([]) == 2
    assert "Refusing to store fake vectors" in capsys.readouterr().err
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openrouter")
    assert job.main(["--dry-run"]) == 2
    assert "PG_DSN is not set" in capsys.readouterr().err


def test_run_on_pull_requests_names_them_and_their_summarizer():
    table = FakeTable([row(1), row(2, llm_data=summary("Adds Jira login"))])
    lines = []
    run(table.fetch, table.save, FakeEmbedder(dimensions=8), model=MODEL, table=PULL_REQUESTS, out=lines.append)
    assert lines[0] == ("Pull requests: to embed: 1; already up to date: 0; "
                        "waiting for a summary: 1 (run summarize_prs.py first)")
    assert lines[-1] == "  Done: 1 pull requests embedded"


class CountingEmbedder(FakeEmbedder):
    """Keeps running totals, as the OpenRouter embedder does."""

    def __init__(self):
        super().__init__(dimensions=8)
        self.total_tokens, self.total_cost = 0, 0.0

    def embed_documents(self, texts):
        self.total_tokens += 10 * len(texts)
        self.total_cost += 0.001 * len(texts)
        return super().embed_documents(texts)


def test_each_table_reports_its_own_tokens_and_cost():
    embedder, lines = CountingEmbedder(), []
    commits = FakeTable([row(i, llm_data=summary(f"Change {i}")) for i in range(1, 4)])
    prs = FakeTable([row(1, llm_data=summary("Adds Jira login"))])
    run(commits.fetch, commits.save, embedder, model=MODEL, table=COMMITS, out=lines.append)
    run(prs.fetch, prs.save, embedder, model=MODEL, table=PULL_REQUESTS, out=lines.append)
    done = [line for line in lines if "Done:" in line]
    assert done == ["  Done: 3 commits embedded; 30 tokens; cost $0.003000",
                    "  Done: 1 pull requests embedded; 10 tokens; cost $0.001000"]


# --- main() with a stand-in database --------------------------------------------------

class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


class FakeConnection:
    """Answers the two queries a dry run makes. `columns` says which tables have the embedding columns."""

    def __init__(self, rows, columns):
        self.rows, self.columns = rows, columns

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        if "information_schema" in query:
            return FakeResult([(params[0] in self.columns,)])
        table = query.split(" FROM ")[1].split()[0]
        return FakeResult([(r.id, r.llm_data, r.embedding_model, r.has_embedding) for r in self.rows[table]])


@pytest.fixture
def database(monkeypatch):
    """main() against a stand-in database: one summarized commit and one summarized pull request."""
    import types

    state = {"columns": {"commits", "pull_requests"}}
    rows = {"commits": [row(1, llm_data=summary("Adds caching"))],
            "pull_requests": [row(1, llm_data=summary("Adds Jira login"))]}
    fake_psycopg = types.SimpleNamespace(connect=lambda dsn, autocommit: FakeConnection(rows, state["columns"]))
    monkeypatch.setitem(__import__("sys").modules, "psycopg", fake_psycopg)
    monkeypatch.setattr(job, "load_local_env", lambda: False)
    monkeypatch.setenv("PG_DSN", "postgresql://stand-in/rag_db")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openrouter")
    return state


def test_main_embeds_commits_and_pull_requests_by_default(database, capsys):
    assert job.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Commits: to embed: 1" in out and "Pull requests: to embed: 1" in out


@pytest.mark.parametrize("only, shown, hidden", [("prs", "Pull requests:", "Commits:"),
                                                 ("commits", "Commits:", "Pull requests:")])
def test_main_only_one_table(database, capsys, only, shown, hidden):
    assert job.main(["--dry-run", "--only", only]) == 0
    out = capsys.readouterr().out
    assert shown in out and hidden not in out


def test_main_without_the_pull_request_migration_still_embeds_commits(database, capsys):
    database["columns"] = {"commits"}
    assert job.main(["--dry-run"]) == 1
    captured = capsys.readouterr()
    assert "Commits: to embed: 1" in captured.out and "Pull requests:" not in captured.out
    assert ("Pull requests: skipped. This database has no embedding columns for them yet; run "
            "backend/ingestion/migrations/002_add_pull_request_embeddings.sql first.") in captured.err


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

            conn.execute("""INSERT INTO pull_requests (id, repository_id, number, title, state, created_at, llm_data)
                VALUES (10, 1, 5, 'Add Jira login', 'closed', now(), %s),
                       (11, 1, 6, 'Untouched', 'open', now(), NULL)""", (summary("Adds Jira login"),))
            assert job.has_embedding_columns(conn, PULL_REQUESTS)
            fetch, save = job.postgres_io(conn, PULL_REQUESTS)
            run(fetch, save, FakeEmbedder(dimensions=8), model="fake", table=PULL_REQUESTS, out=lambda line: None)
            stored = conn.execute(
                "SELECT number, embedding_model, array_length(embedding, 1) FROM pull_requests ORDER BY number"
            ).fetchall()
            assert stored == [(5, "fake", 8), (6, None, None)]

            conn.execute("ALTER TABLE pull_requests DROP COLUMN embedding_model")  # as before migration 002
            assert not job.has_embedding_columns(conn, PULL_REQUESTS)
            assert job.has_embedding_columns(conn, COMMITS)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
