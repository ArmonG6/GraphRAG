"""Embed LLM summaries for semantic search: fills embedding and embedding_model on commits and pull requests.

Run from the backend/ folder (settings come from backend/.env: PG_DSN, OPENROUTER_API_KEY):

    python -m ingestion.embed_summaries --dry-run      # what would be embedded; no API calls, no cost
    python -m ingestion.embed_summaries --limit 5      # try a few of each first
    python -m ingestion.embed_summaries                # everything that needs it
    python -m ingestion.embed_summaries --only prs     # just pull requests (or --only commits)
    python -m ingestion.embed_summaries --redo         # re-embed every summary, e.g. after they were regenerated

The text is the LLM summary in llm_data: enrich.py writes it for commits and summarize_prs.py
for pull requests. A row needs embedding when it has a summary and no embedding yet, or one
made by a different model. Rows without a summary are skipped and counted, so run the
summaries first. Each batch is saved on its own, so a run can be stopped and restarted.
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
class Table:
    """A table whose rows have an LLM summary to embed."""

    name: str        # in Postgres
    title: str       # how the output names its rows
    summarizer: str  # what writes the summaries
    migration: str   # what gives a database that already holds data the embedding columns


COMMITS = Table("commits", "Commits", "enrich.py", "migrations/001_add_commit_embeddings.sql")
PULL_REQUESTS = Table("pull_requests", "Pull requests", "summarize_prs.py",
                      "migrations/002_add_pull_request_embeddings.sql")
TABLES = {"commits": COMMITS, "prs": PULL_REQUESTS}  # the --only choices


@dataclass(frozen=True)
class Row:
    """What the job needs to know about one commit or pull request (never the stored vector itself)."""

    id: int
    llm_data: str | None
    embedding_model: str | None
    has_embedding: bool


@dataclass(frozen=True)
class Work:
    """One row to embed, with the text to send."""

    row_id: int
    text: str


@dataclass
class Plan:
    work: list[Work]
    up_to_date: int = 0
    no_summary: int = 0


# --- Picking the text -----------------------------------------------------------------

def summary_from_llm_data(raw: str | None) -> str | None:
    """The 'summary' field of llm_data (JSON written by enrich.py or summarize_prs.py), if there is one."""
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

def plan_work(rows: Iterable[Row], model: str, *, redo: bool = False, limit: int | None = None) -> Plan:
    """Decide which rows to embed: those with a summary and no embedding from this model."""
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
    fetch: Callable[[], list[Row]],
    save: Callable[[list[tuple[list[float], str, int]]], None],
    embedder: Embeddings | None,
    *,
    model: str,
    table: Table = COMMITS,
    redo: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    batch_size: int = BATCH_SIZE,
    out: Callable[[str], None] = print,
) -> Plan:
    """Embed what needs it in one table. `fetch` reads its rows; `save` writes (vector, model, id) rows for one batch."""
    plan = plan_work(fetch(), model, redo=redo, limit=limit)
    out(f"{table.title}: to embed: {len(plan.work)}; already up to date: {plan.up_to_date}; "
        f"waiting for a summary: {plan.no_summary}" + (f" (run {table.summarizer} first)" if plan.no_summary else ""))
    if dry_run or not plan.work:
        est_tokens = sum(len(w.text) for w in plan.work) // 4
        out(f"  Dry run: about {est_tokens} tokens would be sent; nothing was embedded." if dry_run
            else "  Nothing to do.")
        return plan
    # the embedder keeps running totals, so count this table's share
    tokens_before = getattr(embedder, "total_tokens", None)
    cost_before = getattr(embedder, "total_cost", None)
    done = 0
    for start in range(0, len(plan.work), batch_size):
        batch = plan.work[start:start + batch_size]
        vectors = embedder.embed_documents([w.text for w in batch])
        save([(vector, model, w.row_id) for vector, w in zip(vectors, batch)])
        done += len(batch)
        out(f"  saved {done}/{len(plan.work)}")
    used = ""
    if tokens_before is not None:
        used = (f"; {embedder.total_tokens - tokens_before} tokens; "
                f"cost ${embedder.total_cost - (cost_before or 0.0):.6f}")
    out(f"  Done: {done} {table.title.lower()} embedded{used}")
    return plan


# --- Postgres -------------------------------------------------------------------------

def postgres_io(conn, table: Table = COMMITS):
    """fetch/save functions for one table, bound to a psycopg (v3) connection opened with autocommit=True.

    Each save is then its own committed transaction, so a stopped run keeps what it saved.
    """
    # table.name is one of the constants above, never user input
    select_rows = f"SELECT id, llm_data, embedding_model, embedding IS NOT NULL FROM {table.name} ORDER BY id"
    update_row = f"UPDATE {table.name} SET embedding = %s, embedding_model = %s WHERE id = %s"

    def fetch() -> list[Row]:
        return [Row(*row) for row in conn.execute(select_rows).fetchall()]

    def save(rows: list[tuple[list[float], str, int]]) -> None:
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(update_row, rows)

    return fetch, save


HAS_EMBEDDING_COLUMNS = """
    SELECT count(*) = 2 FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name = %s
      AND column_name IN ('embedding', 'embedding_model')
"""


def has_embedding_columns(conn, table: Table) -> bool:
    return bool(conn.execute(HAS_EMBEDDING_COLUMNS, (table.name,)).fetchone()[0])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Embed the LLM summaries of commits and pull requests in rag_db for semantic search.")
    parser.add_argument("--dry-run", action="store_true", help="show what would be embedded; no API calls")
    parser.add_argument("--only", choices=sorted(TABLES), help="embed just commits or just pull requests")
    parser.add_argument("--limit", type=int, help="embed at most this many of each")
    parser.add_argument("--redo", action="store_true", help="re-embed every row that has a summary")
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
    tables = [TABLES[args.only]] if args.only else [COMMITS, PULL_REQUESTS]
    status = 0
    print(f"Model: {model}")
    # autocommit: each batch's `with conn.transaction()` is then a real, separately committed transaction
    with psycopg.connect(dsn, autocommit=True) as conn:
        for table in tables:
            if not has_embedding_columns(conn, table):
                print(f"{table.title}: skipped. This database has no embedding columns for them yet; "
                      f"run backend/ingestion/{table.migration} first.", file=sys.stderr)
                status = 1
                continue
            fetch, save = postgres_io(conn, table)
            run(fetch, save, embedder, model=model, table=table, redo=args.redo, limit=args.limit,
                dry_run=args.dry_run)
    return status


if __name__ == "__main__":
    sys.exit(main())
