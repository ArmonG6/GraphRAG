# pip install -r ../requirements.txt
#
# LLM pass: fills commits.llm_data for every commit where it is still NULL.
#
# Calls the model through OpenRouter, so any model OpenRouter offers works
# (Claude, GPT, Gemini, Llama, ...). Never put the key in code or commit it.
#
# Settings come from your terminal or from backend/.env; the terminal wins:
#   ENRICH_KEY           OpenRouter key just for this script; without it, OPENROUTER_API_KEY
#   LLM_MODEL            optional; any OpenRouter model slug (default below)
#   PG_DSN               without it: localhost:5433 (see DB below), password in PGPASSWORD
#
#   python enrich.py --limit 5     # test on 5 commits first
#   python enrich.py               # everything still NULL
#
# If the commit came from a pull request (ingest.py stores them), the PR's title,
# description and the PR author's own comments are added to the prompt: they often
# explain the "why", especially for squash merges. Reviews and other people's comments
# are left out on purpose: the summary should describe the author's work, not credit
# them with a reviewer's ideas.
#
# Resumable: each commit is committed on its own, and the query only picks up
# rows where llm_data IS NULL, so you can stop and restart freely.
#
# The model must support tool calling (used for structured output); most current ones do.

import argparse
import json
import os
import time
from pathlib import Path
from typing import List, Literal

import psycopg2
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError

# Used when PG_DSN isn't set: the Docker Postgres from USAGE.md, password via PGPASSWORD.
DB = dict(host="localhost", port=5433, dbname="rag_db", user="postgres")

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"  # backend/.env

DEFAULT_MODEL = "anthropic/claude-haiku-5.5"  # any OpenRouter model slug; LLM_MODEL overrides it

MAX_PATCH_CHARS_PER_FILE = 2000
MAX_PATCH_CHARS_TOTAL = 8000
MAX_FILES_LISTED = 40
MAX_PR_BODY_CHARS = 1500
MAX_PR_COMMENT_CHARS = 1000  # total, across the PR author's comments


class CommitAnalysis(BaseModel):
    summary: str = Field(description="One sentence describing what this commit does and why.")
    task: str = Field(
        description="Short kebab-case name for the component or area of work, e.g. 'git-clone-handling'."
    )
    category: Literal["feature", "bugfix", "refactor", "docs", "test", "chore"]
    priority: Literal["critical", "high", "normal", "low"]
    skills: List[str] = Field(
        description="Up to 5 lowercase skills/technologies this change demonstrates, e.g. ['python', 'git', 'pytest']."
    )


SYSTEM = (
    "You analyze git commits to build a map of which contributors know which parts of a codebase. "
    "Be concrete and concise. Base everything on the commit message and diff you are given; "
    "do not invent details. If a pull request is given, use its description to understand why the "
    "change was made, but summarize what this commit itself does. Priority reflects the urgency implied by the change "
    "(security or data-loss fixes are critical; routine work is normal; typos and cosmetic edits are low)."
)


def load_settings():
    """
    Read backend/.env into the environment. Settings already set in the terminal win.
    Called when the script runs, not on import, so tests never pick up real keys.
    """
    load_dotenv(ENV_FILE, override=False)


def connect():
    """Postgres from PG_DSN if it is set, otherwise the Docker Postgres in DB. GitHub tables are in public."""
    options = "-c search_path=public"
    dsn = os.environ.get("PG_DSN")
    return psycopg2.connect(dsn, options=options) if dsn else psycopg2.connect(options=options, **DB)


def openrouter_key():
    """
    ENRICH_KEY if set: a key just for this script, so one exported in the terminal is never
    mixed up with keys other tools use. Otherwise the OpenRouter key from backend/.env.
    """
    return os.environ.get("ENRICH_KEY") or os.environ.get("OPENROUTER_API_KEY")


def model_name():
    return os.environ.get("LLM_MODEL") or DEFAULT_MODEL


def make_llm():
    key = openrouter_key()
    if not key:
        raise SystemExit("Set OPENROUTER_API_KEY in backend/.env (or ENRICH_KEY in your terminal) "
                         "to your OpenRouter key (sk-or-...) first.")

    # OpenRouter speaks the OpenAI API, so the OpenAI client works with a different base URL.
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(
        model=model_name(),
        api_key=key,
        base_url="https://openrouter.ai/api/v1",
        temperature=0,
        max_tokens=500,
    )
    return llm.with_structured_output(CommitAnalysis, method="function_calling")


# The PR a commit came from: the one it was squash-merged as (merge_commit_sha), else
# one whose branch contained it. NULL-safe when nothing matches.
PR_FOR_COMMIT = """
    SELECT p.id, p.number, p.title, p.body, p.author_id
    FROM pull_requests p
    WHERE p.repository_id = %(repo)s
      AND (p.merge_commit_sha = %(sha)s
           OR EXISTS (SELECT 1 FROM pull_request_commits pc
                      WHERE pc.pull_request_id = p.id AND pc.sha = %(sha)s))
    ORDER BY (p.merge_commit_sha = %(sha)s) DESC, p.merged_at DESC NULLS LAST
    LIMIT 1
"""

# Comments the PR's author wrote on it (page comments and replies on diff lines), oldest first.
PR_AUTHOR_COMMENTS = """
    SELECT body FROM pull_request_comments
    WHERE pull_request_id = %s AND author_id = %s AND body <> ''
    ORDER BY created_at
"""


def build_prompt(message, additions, deletions, files, pr=None, author_comments=()):
    lines = [f"Commit message:\n{message.strip()}\n", f"Total: +{additions or 0} / -{deletions or 0} lines\n"]
    if pr:
        _id, number, title, body, _author = pr
        lines.append(f"From pull request #{number}: {title.strip()}")
        body = (body or "").strip()
        if body:
            if len(body) > MAX_PR_BODY_CHARS:
                body = body[:MAX_PR_BODY_CHARS] + " [truncated]"
            lines.append(f"Pull request description:\n{body}")
        budget = MAX_PR_COMMENT_CHARS
        comments = []
        for c in author_comments:
            if budget <= 0:
                break
            snippet = c.strip()[:budget]
            budget -= len(snippet)
            comments.append(f"- {snippet}")
        if comments:
            lines.append("Comments by the pull request author:\n" + "\n".join(comments))
        lines.append("")
    if not files:
        lines.append("No file changes recorded (likely a merge commit).")
        return "\n".join(lines)

    lines.append(f"Files changed ({len(files)}):")
    for path, status, adds, dels, _patch in files[:MAX_FILES_LISTED]:
        lines.append(f"- {path} [{status}] +{adds}/-{dels}")
    if len(files) > MAX_FILES_LISTED:
        lines.append(f"- ...and {len(files) - MAX_FILES_LISTED} more")

    lines.append("\nDiffs (truncated):")
    budget = MAX_PATCH_CHARS_TOTAL
    for path, _status, _adds, _dels, patch in files:
        if budget <= 0:
            lines.append("[remaining diffs omitted]")
            break
        if not patch:
            continue
        snippet = patch[: min(MAX_PATCH_CHARS_PER_FILE, budget)]
        budget -= len(snippet)
        lines.append(f"--- {path}\n{snippet}")
    return "\n".join(lines)


def analyze(chain, prompt, retries=3):
    messages = [("system", SYSTEM), ("human", prompt)]
    for attempt in range(retries):
        try:
            return chain.invoke(messages).model_dump()
        except ValidationError as e:
            # The model answered but left out or mangled a field. At temperature 0 the same
            # request gets the same answer, so tell it what was wrong before retrying.
            problems = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())
            print(f"    retry with feedback ({problems})")
            messages = [("system", SYSTEM), ("human", prompt + (
                f"\n\nYour previous answer was invalid ({problems}). "
                "Return every field: summary, task, category, priority and skills."))]
        except Exception as e:  # rate limits, transient errors
            wait = 2 ** attempt
            print(f"    retry in {wait}s ({type(e).__name__}: {e})")
            time.sleep(wait)
    return None


def run(limit=None):
    load_settings()
    chain = make_llm()
    conn = connect()

    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('pull_requests') IS NOT NULL")
        have_prs = cur.fetchone()[0]  # False on databases created before PR ingestion
        q = "SELECT id, repository_id, sha, message, additions, deletions FROM commits WHERE llm_data IS NULL ORDER BY id"
        if limit:
            q += f" LIMIT {int(limit)}"
        cur.execute(q)
        todo = cur.fetchall()

    print(f"{len(todo)} commits to analyze with {model_name()}")
    done = failed = 0

    for commit_id, repo_id, sha, message, additions, deletions in todo:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT f.path, cf.status, cf.additions, cf.deletions, cf.patch
                FROM commit_files cf JOIN files f ON f.id = cf.file_id
                WHERE cf.commit_id = %s
                ORDER BY cf.additions + cf.deletions DESC
                """,
                (commit_id,),
            )
            files = cur.fetchall()
            pr = None
            if have_prs:
                cur.execute(PR_FOR_COMMIT, {"repo": repo_id, "sha": sha})
                pr = cur.fetchone()
            author_comments = []
            if pr and pr[4] is not None:
                cur.execute(PR_AUTHOR_COMMENTS, (pr[0], pr[4]))
                author_comments = [row[0] for row in cur.fetchall()]

        result = analyze(chain, build_prompt(message, additions, deletions, files, pr, author_comments))
        if result is None:
            failed += 1
            print(f"  FAILED {sha[:7]}")
            continue

        with conn.cursor() as cur:
            cur.execute("UPDATE commits SET llm_data = %s WHERE id = %s", (json.dumps(result), commit_id))
        conn.commit()

        done += 1
        pr_note = f" (PR #{pr[1]})" if pr else ""
        print(f"  [{done}/{len(todo)}] {sha[:7]}{pr_note} {result['category']:<8} {result['summary'][:70]}")

    conn.close()
    print(f"Done: {done} analyzed, {failed} failed (re-run to retry failures)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="only process this many commits")
    args = ap.parse_args()
    run(args.limit)


if __name__ == "__main__":
    main()