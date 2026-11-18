import json
import os
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from ingestion import enrich
from ingestion import summarize_prs as job
from ingestion.summarize_prs import (
    MAX_COMMIT_SUMMARIES,
    Context,
    PullRequestAnalysis,
    PullRequestRow,
    Totals,
    analyze,
    build_prompt,
    run,
    status_text,
)


def pr(number=7, *, title="Add Jira login", body="Lets people sign in with Jira.", state="closed",
       draft=False, merged=True, author_id=1):
    return PullRequestRow(number, number, title, body, state, draft, merged, author_id)


MERGED = Context(
    author_comments=["Tested against Jira Cloud."],
    commit_summaries=["Adds Jira OAuth login and token refresh."],
    files=[("src/jira/auth.go", "added", 120, 0), ("README.md", "modified", 4, 1)],
)
ANSWER = PullRequestAnalysis(summary="Adds Jira sign-in.", task="jira-auth", category="feature",
                             priority="normal", skills=["go", "oauth"])


def raw(input_tokens=100, output_tokens=20, cost=0.0002):
    token_usage = {} if cost is None else {"cost": cost}
    return AIMessage(content="", response_metadata={"token_usage": token_usage}, usage_metadata={
        "input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens})


def ok(answer=ANSWER, **usage):
    """What with_structured_output(include_raw=True) returns for a valid answer."""
    return {"raw": raw(**usage), "parsed": answer, "parsing_error": None}


def invalid():
    """... and for an answer with a mangled field."""
    try:
        PullRequestAnalysis(summary="x", task="t", category="nonsense", priority="normal", skills=[])
    except ValidationError as error:
        return {"raw": raw(), "parsed": None, "parsing_error": error}


class FakeChain:
    """Hands back the given results in turn; an exception in the list is raised instead."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


# --- The prompt -----------------------------------------------------------------------

@pytest.mark.parametrize("row, expected", [
    (pr(), "merged"),
    (pr(merged=False), "closed without merging"),
    (pr(state="open", merged=False), "open"),
    (pr(state="open", draft=True, merged=False), "open (draft)"),
])
def test_status_text(row, expected):
    assert status_text(row) == expected


def test_a_merged_pull_requests_prompt_has_what_it_changed():
    prompt = build_prompt(pr(), MERGED)
    assert prompt.startswith("Pull request #7: Add Jira login\nStatus: merged")
    assert "Description:\nLets people sign in with Jira." in prompt
    assert "Comments by the pull request author:\n- Tested against Jira Cloud." in prompt
    assert "What the commits it was merged as do:\n- Adds Jira OAuth login and token refresh." in prompt
    assert "Files changed (2):\n- src/jira/auth.go [added] +120/-0\n- README.md [modified] +4/-1" in prompt


@pytest.mark.parametrize("row, says", [
    (pr(merged=False), "Not merged, so it changed no files in the repository."),
    (pr(state="open", merged=False), "Still open, so it has not changed any files in the repository yet."),
])
def test_a_pull_request_that_was_not_merged_changed_nothing(row, says):
    prompt = build_prompt(row, MERGED)
    assert says in prompt
    assert "auth.go" not in prompt and "What the commits" not in prompt


def test_a_missing_description_is_said_so_the_model_does_not_invent_one():
    assert "No description." in build_prompt(pr(body=None), Context())
    assert "No description." in build_prompt(pr(body="  \n "), Context())


def test_a_merged_pull_request_without_recorded_files_says_so():
    assert "No file changes recorded." in build_prompt(pr(), Context())


def test_a_long_description_is_cut_like_enrich_does():
    prompt = build_prompt(pr(body="x" * (enrich.MAX_PR_BODY_CHARS + 50)), Context())
    assert "x" * enrich.MAX_PR_BODY_CHARS + " [truncated]" in prompt
    assert "x" * (enrich.MAX_PR_BODY_CHARS + 1) not in prompt


def test_author_comments_share_enrichs_allowance_oldest_first():
    prompt = build_prompt(pr(), Context(author_comments=["a" * 800, "b" * 800, "c" * 50]))
    assert "- " + "a" * 800 in prompt and "- " + "b" * 200 + "\n" in prompt
    assert "b" * 201 not in prompt and "- c" not in prompt


def test_long_lists_are_cut_with_a_count():
    files = [(f"f{i}.go", "modified", 1, 0) for i in range(enrich.MAX_FILES_LISTED + 3)]
    summaries = [f"Change {i}." for i in range(MAX_COMMIT_SUMMARIES + 2)]
    prompt = build_prompt(pr(), Context(commit_summaries=summaries, files=files))
    assert "- ...and 3 more" in prompt and "- ...and 2 more" in prompt
    assert f"Change {MAX_COMMIT_SUMMARIES}." not in prompt


def test_email_addresses_never_reach_the_model():
    prompt = build_prompt(pr(body="Ask dev.name@corp.example.com"),
                          Context(author_comments=["cc ops@corp.example.com"]))
    assert "@corp.example.com" not in prompt and prompt.count("[email]") == 2


def test_reviews_and_other_peoples_comments_are_never_read():
    queries = job.SELECT_TODO + job.PR_COMMITS + job.PR_FILES + enrich.PR_AUTHOR_COMMENTS
    assert "pull_request_reviews" not in queries
    assert "author_id = %s" in enrich.PR_AUTHOR_COMMENTS  # only the pull request author's comments


# --- Asking the model -----------------------------------------------------------------

def test_the_answer_has_the_same_fields_as_a_commit_summary():
    # so the graph loader flattens it into llm_summary, llm_category and so on, as for commits
    # (not imported here: sync_github_graph.py loads backend/.env when imported, which would
    # point every later test at the real databases)
    assert set(PullRequestAnalysis.model_fields) == set(enrich.CommitAnalysis.model_fields)


def test_analyze_returns_the_answer_and_counts_tokens_and_cost():
    totals = Totals()
    assert analyze(FakeChain(ok()), "prompt", totals) == ANSWER.model_dump()
    assert (totals.input_tokens, totals.output_tokens, totals.cost) == (100, 20, 0.0002)


def test_analyze_retries_a_mangled_answer_with_feedback():
    chain, totals, lines = FakeChain(invalid(), ok()), Totals(), []
    assert analyze(chain, "prompt", totals, out=lines.append) == ANSWER.model_dump()
    retry = chain.calls[1][1][1]
    assert retry.startswith("prompt\n\nYour previous answer was invalid (category:")
    assert totals.input_tokens == 200  # both calls were paid for
    assert lines[0].startswith("    retry with feedback (category:")


def test_analyze_waits_and_retries_after_an_error():
    waits = []
    chain = FakeChain(RuntimeError("rate limited"), ok())
    assert analyze(chain, "prompt", Totals(), sleep=waits.append, out=lambda line: None) == ANSWER.model_dump()
    assert waits == [1]


def test_analyze_gives_up_after_three_tries():
    chain = FakeChain(invalid(), invalid(), invalid())
    assert analyze(chain, "prompt", Totals(), out=lambda line: None) is None
    assert len(chain.calls) == 3


# --- Running it -----------------------------------------------------------------------

def run_with(todo, chain, **kwargs):
    saved, lines = [], []
    totals = run(lambda: todo, lambda row: MERGED if row.merged else Context(), lambda i, data: saved.append((i, data)),
                 chain, model="test-model", out=lines.append, sleep=lambda s: None, **kwargs)
    return totals, saved, lines


def test_run_saves_each_summary_and_skips_failures():
    todo = [pr(1), pr(2, merged=False), pr(3, state="open", merged=False)]
    totals, saved, lines = run_with(todo, FakeChain(ok(), invalid(), invalid(), invalid(), ok(cost=None)))
    assert [pull_request_id for pull_request_id, _ in saved] == [1, 3]
    assert json.loads(saved[0][1]) == ANSWER.model_dump()
    assert (totals.done, totals.failed) == (2, 1)
    assert lines[1] == "Waiting for a summary: 3 (1 merged, 1 closed without merging, 1 open)"
    assert "  FAILED #2" in lines
    assert lines[-1].startswith("Done: 2 summarized, 1 failed (re-run to retry failures); 500 tokens in")
    assert lines[-1].endswith("cost $0.0008")  # 4 calls reported a cost; the last did not


def test_run_with_a_limit_does_only_that_many():
    totals, saved, _ = run_with([pr(1), pr(2), pr(3)], FakeChain(ok(), ok()), limit=2)
    assert [pull_request_id for pull_request_id, _ in saved] == [1, 2]


def test_a_dry_run_shows_the_first_prompt_and_calls_nothing():
    totals, saved, lines = run_with([pr(1), pr(2)], chain=None, dry_run=True)
    assert saved == [] and totals.done == 0
    text = "\n".join(lines)
    assert "The prompt for pull request #1:" in text and "Status: merged" in text
    assert lines[-1] == "Dry run: 2 would be summarized; nothing was sent."


def test_nothing_waiting():
    _, saved, lines = run_with([], chain=None)
    assert saved == [] and lines[-1] == "Nothing to do."


# --- Optional: against a real, THROWAWAY Postgres database ------------------------------

SCHEMA = Path(__file__).resolve().parents[1] / "ingestion" / "schema.sql"


@pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1" or not os.environ.get("PG_DSN"),
                    reason="needs Postgres; set RUN_DB_TESTS=1 and PG_DSN (a throwaway database is used)")
def test_against_a_throwaway_postgres_database():
    import psycopg
    import psycopg2

    dsn = os.environ["PG_DSN"]
    admin_dsn, scratch = dsn.rsplit("/", 1)[0] + "/postgres", "rag_db_summarize_prs_test"
    scratch_dsn = dsn.rsplit("/", 1)[0] + f"/{scratch}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
        admin.execute(f"CREATE DATABASE {scratch}")
    try:
        with psycopg.connect(scratch_dsn, autocommit=True) as db:
            db.execute(SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO users (id, login) VALUES (1, 'author'), (2, 'reviewer')")
            db.execute("INSERT INTO repositories (id, owner_id, name, full_name) VALUES (1, 1, 'r', 'owner/r')")
            merge_id = db.execute("INSERT INTO commits (repository_id, sha, message, llm_data) VALUES "
                                  "(1, repeat('a', 40), 'Add Jira login (#5)', %s) RETURNING id",
                                  (json.dumps({"summary": "Adds Jira OAuth login."}),)).fetchone()[0]
            file_id = db.execute("INSERT INTO files (repository_id, path) VALUES (1, 'src/jira/auth.go') "
                                 "RETURNING id").fetchone()[0]
            db.execute("INSERT INTO commit_files (commit_id, file_id, status, additions, deletions) "
                       "VALUES (%s, %s, 'added', 120, 0)", (merge_id, file_id))
            db.execute("""INSERT INTO pull_requests (id, repository_id, number, title, body, state, author_id,
                                                     created_at, merged_at, merge_commit_sha) VALUES
                (10, 1, 5, 'Add Jira login', 'Sign in with Jira.', 'closed', 1, now(), now(), repeat('a', 40)),
                (11, 1, 6, 'Try a new cache', NULL, 'closed', 1, now(), NULL, NULL)""")
            db.execute("""INSERT INTO pull_request_reviews (id, pull_request_id, reviewer_id, state, body)
                          VALUES (1, 10, 2, 'CHANGES_REQUESTED', 'REVIEWER IDEA: use PKCE')""")
            db.execute("""INSERT INTO pull_request_comments (github_id, kind, pull_request_id, author_id, body, created_at)
                          VALUES (1, 'conversation', 10, 2, 'REVIEWER COMMENT', now()),
                                 (2, 'conversation', 10, 1, 'Tested on Jira Cloud.', now())""")

        conn = psycopg2.connect(scratch_dsn)
        try:
            fetch_todo, fetch_context, save = job.postgres_io(conn)
            todo = fetch_todo()
            assert [(row.number, row.merged) for row in todo] == [(5, True), (6, False)]
            merged_prompt = build_prompt(todo[0], fetch_context(todo[0]))
            assert "Tested on Jira Cloud." in merged_prompt
            assert "Adds Jira OAuth login." in merged_prompt and "src/jira/auth.go [added] +120/-0" in merged_prompt
            assert "REVIEWER" not in merged_prompt
            assert fetch_context(todo[1]) == Context()

            totals = run(fetch_todo, fetch_context, save, FakeChain(ok(), ok()), model="test-model",
                         out=lambda line: None)
            assert totals.done == 2 and fetch_todo() == []  # a second run has nothing left to do
            with conn.cursor() as cur:
                cur.execute("SELECT llm_data FROM pull_requests ORDER BY id")
                assert [json.loads(row[0])["summary"] for row in cur.fetchall()] == ["Adds Jira sign-in."] * 2
        finally:
            conn.close()
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
