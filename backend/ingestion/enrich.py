# pip install langchain-openai psycopg2-binary pydantic     # for OpenRouter
# pip install langchain-anthropic                            # only if using a direct Anthropic key
#
# LLM pass: fills commits.llm_data for every commit where it is still NULL.
#
# Pick ONE provider by setting its key (never put keys in code or commit them):
#
#   OpenRouter (key starts with sk-or-):
#     export ENRICH_KEY=sk-or-...      # dedicated key for this script
#     default model: anthropic/claude-haiku-5.5
#
#   Anthropic directly (key starts with sk-ant-):
#     export ANTHROPIC_API_KEY=sk-ant-...
#     default model: claude-haiku-5-5
#
#   export PGPASSWORD=postgres
#   python enrich.py --limit 5     # test on 5 commits first
#   python enrich.py               # everything still NULL
#
# Override the model with LLM_MODEL=... (OpenRouter slugs look like anthropic/claude-sonnet-5.5).
#
# Resumable: each commit is committed on its own, and the query only picks up
# rows where llm_data IS NULL, so you can stop and restart freely.
#
# To use a different LLM, change make_llm() only; the rest is provider-agnostic
# thanks to LangChain's with_structured_output.

import argparse
import json
import os
import time
from typing import List, Literal

import psycopg2
from pydantic import BaseModel, Field

DB = dict(host="localhost", port=5433, dbname="rag_db", user="postgres")  # password via PGPASSWORD

# Dedicated key for this script, so it is never confused with the key Claude Code uses.
OPENROUTER_KEY = os.environ.get("ENRICH_KEY")
USE_OPENROUTER = bool(OPENROUTER_KEY)
MODEL = os.environ.get(
    "LLM_MODEL",
    "anthropic/claude-haiku-5.5" if USE_OPENROUTER else "claude-haiku-5-5",
)

MAX_PATCH_CHARS_PER_FILE = 2000
MAX_PATCH_CHARS_TOTAL = 8000
MAX_FILES_LISTED = 40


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
    "do not invent details. Priority reflects the urgency implied by the change "
    "(security or data-loss fixes are critical; routine work is normal; typos and cosmetic edits are low)."
)


def make_llm():
    if USE_OPENROUTER:
        # OpenRouter speaks the OpenAI API, so the OpenAI client works with a different base URL.
        from langchain_openai import ChatOpenAI

        llm = ChatOpenAI(
            model=MODEL,
            api_key=OPENROUTER_KEY,
            base_url="https://openrouter.ai/api/v1",
            temperature=0,
            max_tokens=500,
        )
        return llm.with_structured_output(CommitAnalysis, method="function_calling")

    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Set ENRICH_KEY (OpenRouter, sk-or-...) or ANTHROPIC_API_KEY (sk-ant-...) first.")

    from langchain_anthropic import ChatAnthropic

    llm = ChatAnthropic(model=MODEL, temperature=0, max_tokens=500)
    return llm.with_structured_output(CommitAnalysis)


def build_prompt(message, additions, deletions, files):
    lines = [f"Commit message:\n{message.strip()}\n", f"Total: +{additions or 0} / -{deletions or 0} lines\n"]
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
    for attempt in range(retries):
        try:
            result = chain.invoke([("system", SYSTEM), ("human", prompt)])
            return result.model_dump()
        except Exception as e:  # rate limits, transient errors, bad output
            wait = 2 ** attempt
            print(f"    retry in {wait}s ({type(e).__name__}: {e})")
            time.sleep(wait)
    return None


def run(limit=None):
    chain = make_llm()
    conn = psycopg2.connect(**DB)

    with conn.cursor() as cur:
        q = "SELECT id, sha, message, additions, deletions FROM commits WHERE llm_data IS NULL ORDER BY id"
        if limit:
            q += f" LIMIT {int(limit)}"
        cur.execute(q)
        todo = cur.fetchall()

    print(f"{len(todo)} commits to analyze with {MODEL}")
    done = failed = 0

    for commit_id, sha, message, additions, deletions in todo:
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

        result = analyze(chain, build_prompt(message, additions, deletions, files))
        if result is None:
            failed += 1
            print(f"  FAILED {sha[:7]}")
            continue

        with conn.cursor() as cur:
            cur.execute("UPDATE commits SET llm_data = %s WHERE id = %s", (json.dumps(result), commit_id))
        conn.commit()

        done += 1
        print(f"  [{done}/{len(todo)}] {sha[:7]} {result['category']:<8} {result['summary'][:70]}")

    conn.close()
    print(f"Done: {done} analyzed, {failed} failed (re-run to retry failures)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="only process this many commits")
    args = ap.parse_args()
    run(args.limit)


if __name__ == "__main__":
    main()