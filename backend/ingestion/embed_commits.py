"""Embed commit summaries for semantic search: fills commits.embedding and embedding_model.

Run from the backend/ folder (settings come from backend/.env: PG_DSN, OPENROUTER_API_KEY):

    python -m ingestion.embed_commits --dry-run    # what would be embedded; no API calls, no cost
    python -m ingestion.embed_commits --limit 5    # try a few first
    python -m ingestion.embed_commits              # everything that needs it
    python -m ingestion.embed_commits --redo       # re-embed every summary, e.g. after enrich.py regenerated them

The text is the LLM summary that enrich.py stores in commits.llm_data. A commit
needs embedding when it has a summary and no embedding yet, or one made by a
different model. Commits without a summary are skipped and counted, so run
enrich.py first. Each batch is saved on its own, so a run can be stopped and restarted.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from langchain_core.embeddings import Embeddings

from app.config import load_local_env
from app.llm.context_assembly import llm_safe
from app.llm.embedding_provider import BATCH_SIZE, DEFAULT_MODEL, get_embedder

MAX_TEXT_CHARS = 2000  # a summary is one sentence; this only caps a runaway one


@dataclass(frozen=True)
class CommitRow:
    """What the job needs to know about one commit (never the stored vector itself)."""

    id: int
    llm_data: str | None
    embedding_model: str | None
    has_embedding: bool


@dataclass(frozen=True)
class Work:
    """One commit to embed, with the text to send."""

    commit_id: int
    text: str


@dataclass
class Plan:
    work: list[Work]
    up_to_date: int = 0
    no_summary: int = 0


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


def text_to_embed(llm_data: str | None) -> str | None:
    """The summary with email addresses hidden and whitespace collapsed, or None when there is no summary.

    The text is sent to an outside embedding service, so it gets the same treatment as LLM context.
    """
    summary = summary_from_llm_data(llm_data)
    if not summary:
        return None
    return " ".join(llm_safe(summary).split())[:MAX_TEXT_CHARS] or None


# --- Deciding what needs work ---------------------------------------------------------

def plan_work(rows: Iterable[CommitRow], model: str, *, redo: bool = False, limit: int | None = None) -> Plan:
    """Decide which commits to embed: those with a summary and no embedding from this model."""
    plan = Plan(work=[])
    for row in rows:
        text = text_to_embed(row.llm_data)
        if text is None:
            plan.no_summary += 1
            continue
        if row.has_embedding and row.embedding_model == model and not redo:
            plan.up_to_date += 1
            continue
        plan.work.append(Work(row.id, text))
    if limit is not None:
        plan.work = plan.work[:limit]
    return plan


# --- Running it -----------------------------------------------------------------------

def run(
    fetch: Callable[[], list[CommitRow]],
    save: Callable[[list[tuple[list[float], str, int]]], None],
    embedder: Embeddings | None,
    *,
    model: str,
    redo: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    batch_size: int = BATCH_SIZE,
    out: Callable[[str], None] = print,
) -> Plan:
    """Embed what needs it. `fetch` reads commits; `save` writes (vector, model, id) rows for one batch."""
    plan = plan_work(fetch(), model, redo=redo, limit=limit)
    out(f"Model: {model}")
    out(f"To embed: {len(plan.work)}; already up to date: {plan.up_to_date}; "
        f"waiting for a summary: {plan.no_summary}" + (" (run enrich.py first)" if plan.no_summary else ""))
    if dry_run or not plan.work:
        est_tokens = sum(len(w.text) for w in plan.work) // 4
        out(f"Dry run: about {est_tokens} tokens would be sent; nothing was embedded." if dry_run
            else "Nothing to do.")
        return plan
    done = 0
    for start in range(0, len(plan.work), batch_size):
        batch = plan.work[start:start + batch_size]
        vectors = embedder.embed_documents([w.text for w in batch])
        save([(vector, model, w.commit_id) for vector, w in zip(vectors, batch)])
        done += len(batch)
        out(f"  saved {done}/{len(plan.work)}")
    tokens, cost = getattr(embedder, "total_tokens", None), getattr(embedder, "total_cost", None)
    out(f"Done: {done} commits embedded" + (f"; {tokens} tokens; cost ${cost:.6f}" if tokens is not None else ""))
    return plan


# --- Postgres -------------------------------------------------------------------------

SELECT_ROWS = """
    SELECT id, llm_data, embedding_model, embedding IS NOT NULL
    FROM commits ORDER BY id
"""
UPDATE_ROW = "UPDATE commits SET embedding = %s, embedding_model = %s WHERE id = %s"


def postgres_io(conn):
    """fetch/save functions bound to a psycopg (v3) connection opened with autocommit=True.

    Each save is then its own committed transaction, so a stopped run keeps what it saved.
    """
    def fetch() -> list[CommitRow]:
        return [CommitRow(*row) for row in conn.execute(SELECT_ROWS).fetchall()]

    def save(rows: list[tuple[list[float], str, int]]) -> None:
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(UPDATE_ROW, rows)

    return fetch, save


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Embed commit summaries in rag_db for semantic search.")
    parser.add_argument("--dry-run", action="store_true", help="show what would be embedded; no API calls")
    parser.add_argument("--limit", type=int, help="embed at most this many commits")
    parser.add_argument("--redo", action="store_true", help="re-embed every commit that has a summary")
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
