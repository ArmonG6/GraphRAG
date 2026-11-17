"""Summarize pull requests with an LLM: fills pull_requests.llm_data.

Run from the backend/ folder. Settings are enrich.py's, from your terminal or backend/.env
(ENRICH_KEY or OPENROUTER_API_KEY, LLM_MODEL, PG_DSN):

    python -m ingestion.summarize_prs --dry-run    # how many are waiting, and one full prompt; no LLM calls
    python -m ingestion.summarize_prs --limit 5    # try a few first
    python -m ingestion.summarize_prs              # every pull request without a summary

Run it after enrich.py: a merged pull request's prompt includes the summary of the commit it
became. The answer has the same fields as a commit summary (summary, task, category, priority,
skills), so the graph loader turns them into llm_summary, llm_category and so on, as for commits.

The prompt has the title, whether it was merged, the description and the author's own comments
and, if merged, the files changed and the summaries of the stored commits it became. Reviews and
other people's comments are left out on purpose, as in enrich.py: the summary describes the
change, and who reviewed it comes from the graph.

Resumable: each summary is saved on its own, and only pull requests whose llm_data is NULL are
picked up, so a run can be stopped and restarted.
"""

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import Field

from app.llm.context_assembly import llm_safe
from ingestion import enrich
from ingestion.embed_summaries import summary_from_llm_data

MAX_COMMIT_SUMMARIES = 10  # a squash merge has one; a merged branch can have many

SYSTEM = (
    "You analyze pull requests to build a map of which contributors know which parts of a codebase. "
    "Be concrete and concise. Base everything on what you are given: the title, the description, the "
    "author's own comments and, for a merged pull request, the files it changed and what its commits do. "
    "Do not invent details: if you are given little, keep the summary short and general. "
    "For a pull request that was closed without merging or is still open, say what it proposes, "
    "not what it did. Priority reflects the urgency implied by the change (security or data-loss fixes "
    "are critical; routine work is normal; typos and cosmetic edits are low)."
)


class PullRequestAnalysis(enrich.CommitAnalysis):
    """The same fields as a commit summary, so the graph loader handles both alike."""

    summary: str = Field(
        description="One sentence describing what this pull request does and why "
                    "(or, if it was not merged, what it proposes)."
    )


@dataclass(frozen=True)
class PullRequestRow:
    id: int
    number: int
    title: str
    body: str | None
    state: str  # 'open' or 'closed'
    draft: bool
    merged: bool
    author_id: int | None


@dataclass(frozen=True)
class Context:
    """What else the prompt uses, read from the database for one pull request."""

    author_comments: list[str] = field(default_factory=list)
    commit_summaries: list[str] = field(default_factory=list)  # merged pull requests only
    files: list[tuple[str, str, int, int]] = field(default_factory=list)  # path, status, additions, deletions


@dataclass
class Totals:
    done: int = 0
    failed: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float | None = None  # what OpenRouter reported, if it did

    def add_usage(self, raw) -> None:
        usage = getattr(raw, "usage_metadata", None) or {}
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        cost = ((getattr(raw, "response_metadata", None) or {}).get("token_usage") or {}).get("cost")
        if cost is not None:
            self.cost = (self.cost or 0.0) + float(cost)


# --- The prompt -----------------------------------------------------------------------

def status_text(pr: PullRequestRow) -> str:
    if pr.merged:
        return "merged"
    if pr.state == "closed":
        return "closed without merging"
    return "open (draft)" if pr.draft else "open"


def _author_comment_lines(comments: list[str]) -> list[str]:
    """The author's comments, oldest first, within enrich.py's total allowance."""
    budget, lines = enrich.MAX_PR_COMMENT_CHARS, []
    for comment in comments:
        if budget <= 0:
            break
        snippet = comment.strip()[:budget]
        budget -= len(snippet)
        if snippet:
            lines.append(f"- {snippet}")
    return lines


def build_prompt(pr: PullRequestRow, ctx: Context) -> str:
    lines = [f"Pull request #{pr.number}: {pr.title.strip()}", f"Status: {status_text(pr)}", ""]

    body = (pr.body or "").strip()
    if len(body) > enrich.MAX_PR_BODY_CHARS:
        body = body[:enrich.MAX_PR_BODY_CHARS] + " [truncated]"
    lines += ["Description:", body, ""] if body else ["No description.", ""]

    comments = _author_comment_lines(ctx.author_comments)
    if comments:
        lines += ["Comments by the pull request author:", *comments, ""]

    if not pr.merged:
        lines.append("Not merged, so it changed no files in the repository." if pr.state == "closed"
                     else "Still open, so it has not changed any files in the repository yet.")
    else:
        summaries = ctx.commit_summaries
        if summaries:
            lines.append("What the commits it was merged as do:")
            lines += [f"- {s}" for s in summaries[:MAX_COMMIT_SUMMARIES]]
            if len(summaries) > MAX_COMMIT_SUMMARIES:
                lines.append(f"- ...and {len(summaries) - MAX_COMMIT_SUMMARIES} more")
            lines.append("")
        if ctx.files:
            lines.append(f"Files changed ({len(ctx.files)}):")
            for path, status, additions, deletions in ctx.files[:enrich.MAX_FILES_LISTED]:
                lines.append(f"- {path} [{status}] +{additions}/-{deletions}")
            if len(ctx.files) > enrich.MAX_FILES_LISTED:
                lines.append(f"- ...and {len(ctx.files) - enrich.MAX_FILES_LISTED} more")
        else:
            lines.append("No file changes recorded.")

    # The prompt goes to an outside AI service, which needs nobody's email address.
    return llm_safe("\n".join(lines)).strip()


# --- Asking the model -----------------------------------------------------------------

def make_llm():
    """enrich.py's model and key, answering in PullRequestAnalysis's fields."""
    key = enrich.openrouter_key()
    if not key:
        raise SystemExit("Set OPENROUTER_API_KEY in backend/.env (or ENRICH_KEY in your terminal) "
                         "to your OpenRouter key (sk-or-...) first.")

    from langchain_openai import ChatOpenAI  # imported here so tests need no API client

    llm = ChatOpenAI(model=enrich.model_name(), api_key=key, base_url="https://openrouter.ai/api/v1",
                     temperature=0, max_tokens=500)
    # include_raw: the raw answer carries the token counts and cost, and a mangled answer comes
    # back as parsing_error instead of raising, so it can be retried with feedback
    return llm.with_structured_output(PullRequestAnalysis, method="function_calling", include_raw=True)


def _problems(error) -> str:
    errors = getattr(error, "errors", None)
    if callable(errors):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in errors())
    return str(error)[:200]


def analyze(chain, prompt: str, totals: Totals, *, retries: int = 3,
            sleep: Callable[[float], None] = time.sleep, out: Callable[[str], None] = print) -> dict | None:
    """The model's answer as a dict, or None if it never gave a valid one."""
    messages = [("system", SYSTEM), ("human", prompt)]
    for attempt in range(retries):
        try:
            result = chain.invoke(messages)
        except Exception as e:  # noqa: BLE001 -- rate limits and other passing errors
            wait = 2 ** attempt
            out(f"    retry in {wait}s ({type(e).__name__}: {e})")
            sleep(wait)
            continue
        totals.add_usage(result.get("raw"))
        if result.get("parsed") is not None:
            return result["parsed"].model_dump()
        # The model answered but left out or mangled a field. At temperature 0 the same request
        # gets the same answer, so say what was wrong before retrying.
        problems = _problems(result.get("parsing_error"))
        out(f"    retry with feedback ({problems})")
        messages = [("system", SYSTEM), ("human", prompt + (
            f"\n\nYour previous answer was invalid ({problems}). "
            "Return every field: summary, task, category, priority and skills."))]
    return None


# --- Running it -----------------------------------------------------------------------

def run(
    fetch_todo: Callable[[], list[PullRequestRow]],
    fetch_context: Callable[[PullRequestRow], Context],
    save: Callable[[int, str], None],
    chain,
    *,
    model: str,
    limit: int | None = None,
    dry_run: bool = False,
    out: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
) -> Totals:
    """Summarize every pull request `fetch_todo` returns; `save` writes (id, llm_data JSON)."""
    todo = fetch_todo()
    kinds = {kind: sum(status_text(pr).startswith(kind) for pr in todo)
             for kind in ("merged", "closed without merging", "open")}
    out(f"Model: {model}")
    out(f"Waiting for a summary: {len(todo)} ("
        + ", ".join(f"{n} {kind}" for kind, n in kinds.items()) + ")")
    if limit is not None:
        todo = todo[:limit]
    totals = Totals()
    if dry_run or not todo:
        if dry_run and todo:
            out(f"\nThe prompt for pull request #{todo[0].number}:\n\n{build_prompt(todo[0], fetch_context(todo[0]))}\n")
            out(f"Dry run: {len(todo)} would be summarized; nothing was sent.")
        else:
            out("Nothing to do.")
        return totals

    for pr in todo:
        result = analyze(chain, build_prompt(pr, fetch_context(pr)), totals, out=out, sleep=sleep)
        if result is None:
            totals.failed += 1
            out(f"  FAILED #{pr.number}")
            continue
        save(pr.id, json.dumps(result))
        totals.done += 1
        out(f"  [{totals.done}/{len(todo)}] #{pr.number} {status_text(pr):<22} {result['category']:<8} "
            f"{result['summary'][:70]}")

    cost = f"; cost ${totals.cost:.4f}" if totals.cost is not None else ""
    out(f"Done: {totals.done} summarized, {totals.failed} failed (re-run to retry failures); "
        f"{totals.input_tokens} tokens in, {totals.output_tokens} out{cost}")
    return totals


# --- Postgres -------------------------------------------------------------------------

SELECT_TODO = """
    SELECT id, number, title, body, state, draft, merged_at IS NOT NULL, author_id
    FROM pull_requests WHERE llm_data IS NULL ORDER BY id
"""

# The stored commits a merged pull request became (its squash or merge commit) or contained (its
# branch commits), leaving out merge commits, which repeat their parents' changes. The same
# commits ingestion/expertise.py takes a pull request's files from.
PR_COMMITS = """
    SELECT c.id, c.llm_data
    FROM pull_requests p
    JOIN commits c ON c.repository_id = p.repository_id
    WHERE p.id = %(pr)s AND p.merged_at IS NOT NULL
      AND (c.sha = p.merge_commit_sha
           OR c.sha IN (SELECT pc.sha FROM pull_request_commits pc WHERE pc.pull_request_id = p.id))
      AND NOT EXISTS (SELECT 1 FROM commit_parents mp WHERE mp.commit_id = c.id AND mp.position > 0)
    ORDER BY c.committed_at, c.id
"""

# Their files, one row per path, biggest change first.
PR_FILES = """
    SELECT f.path, string_agg(DISTINCT cf.status, '/'),
           coalesce(sum(cf.additions), 0), coalesce(sum(cf.deletions), 0)
    FROM commit_files cf JOIN files f ON f.id = cf.file_id
    WHERE cf.commit_id = ANY(%(ids)s)
    GROUP BY f.path
    ORDER BY coalesce(sum(cf.additions), 0) + coalesce(sum(cf.deletions), 0) DESC, f.path
"""


def postgres_io(conn):
    """fetch_todo, fetch_context and save, bound to a psycopg2 connection from enrich.connect()."""

    def fetch_todo() -> list[PullRequestRow]:
        with conn.cursor() as cur:
            cur.execute(SELECT_TODO)
            return [PullRequestRow(*row) for row in cur.fetchall()]

    def fetch_context(pr: PullRequestRow) -> Context:
        with conn.cursor() as cur:
            comments = []
            if pr.author_id is not None:
                cur.execute(enrich.PR_AUTHOR_COMMENTS, (pr.id, pr.author_id))
                comments = [row[0] for row in cur.fetchall()]
            cur.execute(PR_COMMITS, {"pr": pr.id})
            commits = cur.fetchall()
            files = []
            if commits:
                cur.execute(PR_FILES, {"ids": [commit_id for commit_id, _ in commits]})
                files = [(path, status, int(adds), int(dels)) for path, status, adds, dels in cur.fetchall()]
        conn.rollback()  # end the read-only transaction psycopg2 opened
        summaries = [s for s in (summary_from_llm_data(raw) for _, raw in commits) if s]
        return Context(author_comments=comments, commit_summaries=summaries, files=files)

    def save(pr_id: int, llm_data: str) -> None:
        with conn.cursor() as cur:
            cur.execute("UPDATE pull_requests SET llm_data = %s WHERE id = %s", (llm_data, pr_id))
        conn.commit()  # each summary on its own, so a stopped run keeps what it saved

    return fetch_todo, fetch_context, save


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize pull requests in rag_db with an LLM.")
    parser.add_argument("--dry-run", action="store_true",
                        help="show how many are waiting and one full prompt; no LLM calls")
    parser.add_argument("--limit", type=int, help="summarize at most this many pull requests")
    args = parser.parse_args(argv)

    enrich.load_settings()
    chain = None if args.dry_run else make_llm()
    conn = enrich.connect()
    try:
        fetch_todo, fetch_context, save = postgres_io(conn)
        run(fetch_todo, fetch_context, save, chain, model=enrich.model_name(),
            limit=args.limit, dry_run=args.dry_run)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
