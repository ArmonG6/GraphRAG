"""Embed commits for semantic search: fills commits.embedding, embedding_model and embedding_source.

Run from the backend/ folder (settings come from backend/.env: PG_DSN, OPENROUTER_API_KEY):

    python -m ingestion.embed_commits --dry-run    # what would be embedded; no API calls, no cost
    python -m ingestion.embed_commits --limit 5    # try a few first
    python -m ingestion.embed_commits              # everything that needs it
    python -m ingestion.embed_commits --redo       # re-embed every commit

A commit needs (re-)embedding when it has no embedding yet, was embedded with a
different model, or was embedded from its message and now has an LLM summary.
The text is the summary from llm_data when there is one, otherwise the commit
message. Each batch is saved on its own, so a run can be stopped and restarted.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from langchain_core.embeddings import Embeddings

from app.config import load_local_env
from app.llm.embedding_provider import BATCH_SIZE, DEFAULT_MODEL, get_embedder

MAX_TEXT_CHARS = 2000  # the gist of a commit is at the start; keeps requests small
TRAILER_RE = re.compile(r"^\s*(co-authored-by|signed-off-by|reviewed-by|acked-by|change-id)\s*:.*$",
                        re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class CommitRow:
    """What the job needs to know about one commit (never the stored vector itself)."""

    id: int
    message: str
    llm_data: str | None
    embedding_model: str | None
    embedding_source: str | None
    has_embedding: bool


@dataclass(frozen=True)
class Work:
    """One commit to embed: which text, and where it came from."""

    commit_id: int
    source: str  # "summary" or "message"
    text: str


@dataclass
class Plan:
    work: list[Work]
    up_to_date: int = 0
    no_text: int = 0


# --- Picking the text -----------------------------------------------------------------

def summary_from_llm_data(raw: str | None) -> str | None:
    """The 'summary' field of commits.llm_data (JSON written by enrich.py), if there is one."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    summary = data.get("summary") if isinstance(data, dict) else None
    return summary.strip() if isinstance(summary, str) and summary.strip() else None


def clean_message(message: str) -> str:
    """Drop git trailers (Co-authored-by, Signed-off-by, ...), collapse whitespace, cap the length."""
    without_trailers = TRAILER_RE.sub("", message or "")
    return " ".join(without_trailers.split())[:MAX_TEXT_CHARS]


def choose_text(message: str, llm_data: str | None) -> tuple[str, str] | None:
    """(source, text) to embed: the LLM summary if present, else the cleaned message, else None."""
    summary = summary_from_llm_data(llm_data)
    if summary:
        return "summary", " ".join(summary.split())[:MAX_TEXT_CHARS]
    text = clean_message(message)
    return ("message", text) if text else None


# --- Deciding what needs work ---------------------------------------------------------

def plan_work(rows: Iterable[CommitRow], model: str, *, redo: bool = False, limit: int | None = None) -> Plan:
    """Decide which commits to embed. Skips commits already embedded from the same text source and model."""
    plan = Plan(work=[])
    for row in rows:
        choice = choose_text(row.message, row.llm_data)
        if choice is None:
            plan.no_text += 1
            continue
        source, text = choice
        current = row.has_embedding and row.embedding_model == model and row.embedding_source == source
        if current and not redo:
            plan.up_to_date += 1
            continue
        plan.work.append(Work(row.id, source, text))
    if limit is not None:
        plan.work = plan.work[:limit]
    return plan


# --- Running it -----------------------------------------------------------------------

def run(
    fetch: Callable[[], list[CommitRow]],
    save: Callable[[list[tuple[list[float], str, str, int]]], None],
    embedder: Embeddings | None,
    *,
    model: str,
    redo: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    batch_size: int = BATCH_SIZE,
    out: Callable[[str], None] = print,
) -> Plan:
    """Embed what needs it. `fetch` reads commits; `save` writes (vector, model, source, id) rows for one batch."""
    plan = plan_work(fetch(), model, redo=redo, limit=limit)
    by_source = {s: sum(1 for w in plan.work if w.source == s) for s in ("summary", "message")}
    out(f"Model: {model}")
    out(f"To embed: {len(plan.work)} (from summary: {by_source['summary']}, from message: {by_source['message']}); "
        f"already up to date: {plan.up_to_date}; no usable text: {plan.no_text}")
    if dry_run or not plan.work:
        est_tokens = sum(len(w.text) for w in plan.work) // 4
        out(f"Dry run: about {est_tokens} tokens would be sent; nothing was embedded." if dry_run
            else "Nothing to do.")
        return plan
    done = 0
    for start in range(0, len(plan.work), batch_size):
        batch = plan.work[start:start + batch_size]
        vectors = embedder.embed_documents([w.text for w in batch])
        save([(vector, model, w.source, w.commit_id) for vector, w in zip(vectors, batch)])
        done += len(batch)
        out(f"  saved {done}/{len(plan.work)}")
    tokens, cost = getattr(embedder, "total_tokens", None), getattr(embedder, "total_cost", None)
    out(f"Done: {done} commits embedded" + (f"; {tokens} tokens; cost ${cost:.6f}" if tokens is not None else ""))
    return plan


# --- Postgres -------------------------------------------------------------------------

SELECT_ROWS = """
    SELECT id, message, llm_data, embedding_model, embedding_source, embedding IS NOT NULL
    FROM commits ORDER BY id
"""
UPDATE_ROW = "UPDATE commits SET embedding = %s, embedding_model = %s, embedding_source = %s WHERE id = %s"


def postgres_io(conn):
    """fetch/save functions bound to a psycopg (v3) connection opened with autocommit=True.

    Each save is then its own committed transaction, so a stopped run keeps what it saved.
    """
    def fetch() -> list[CommitRow]:
        return [CommitRow(*row) for row in conn.execute(SELECT_ROWS).fetchall()]

    def save(rows: list[tuple[list[float], str, str, int]]) -> None:
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(UPDATE_ROW, rows)

    return fetch, save


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Embed commits in rag_db for semantic search.")
    parser.add_argument("--dry-run", action="store_true", help="show what would be embedded; no API calls")
    parser.add_argument("--limit", type=int, help="embed at most this many commits")
    parser.add_argument("--redo", action="store_true", help="re-embed every commit")
    parser.add_argument("--provider", help="'openrouter' (default) or 'fake' (tests only, needs --allow-fake)")
    parser.add_argument("--allow-fake", action="store_true", help="allow storing fake vectors (testing only)")
    args = parser.parse_args(argv)

    load_local_env()
    provider = (args.provider or os.environ.get("EMBEDDING_PROVIDER") or "openrouter").strip().lower()
    if provider == "fake" and not args.allow_fake:
        print("Refusing to store fake vectors in the database. Set EMBEDDING_PROVIDER=openrouter "
              "(or pass --allow-fake for a throwaway test database).", file=sys.stderr)
        return 2
    dsn = os.environ.get("PG_DSN")
    if not dsn:
        print("PG_DSN is not set. Add it to backend/.env.", file=sys.stderr)
        return 2

    import psycopg  # imported here so the rest of the module (and its tests) need no database driver

    embedder = None if args.dry_run else get_embedder(provider)
    model = embedder.model if embedder else ("fake" if provider == "fake" else os.environ.get("EMBEDDING_MODEL") or DEFAULT_MODEL)
    # autocommit: each batch's `with conn.transaction()` is then a real, separately committed transaction
    with psycopg.connect(dsn, autocommit=True) as conn:
        fetch, save = postgres_io(conn)
        run(fetch, save, embedder, model=model, redo=args.redo, limit=args.limit, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
