#!/usr/bin/env python3
"""
sync_github_graph.py - Project the GitHub/RAG Postgres schema (schema.sql) into Neo4j.

Postgres is the source of truth; Neo4j is a rebuildable graph projection. Every write is a
MERGE keyed on `pg_id`, so you can re-run it any time (e.g. after the LLM job fills llm_data).

Graph model (matches the header of schema.sql)
  Nodes           (:User) (:Repository) (:Commit) (:File) (:PullRequest)   key: pg_id = table id
  Relationships   (:User)-[:OWNS]->(:Repository)
                  (:User)-[:CONTRIBUTES_TO {contributions}]->(:Repository)
                  (:User)-[:AUTHORED]->(:Commit)
                  (:Commit)-[:IN]->(:Repository)
                  (:Commit)-[:PARENT {position}]->(:Commit)         matched on (repository_id, sha)
                  (:Commit)-[:MODIFIES {status, additions, deletions, previous_filename}]->(:File)
                  (:File)-[:IN]->(:Repository)
                  (:User)-[:OPENED]->(:PullRequest)
                  (:PullRequest)-[:IN]->(:Repository)
                  (:PullRequest)-[:INCLUDES]->(:Commit)             matched on (repository_id, sha)
                  (:PullRequest)-[:MERGED_AS]->(:Commit)            merge_commit_sha, same repository
                  (:User)-[:REVIEWED {state, body, commit_sha, submitted_at, html_url}]->(:PullRequest)
                  (:User)-[:COMMENTED_ON {kind, path, body, review_id, created_at, html_url}]->(:PullRequest)

REVIEWED and COMMENTED_ON are keyed on a relationship pg_id (review id / comment row id), because
one user can review or comment on the same PR many times and those must stay separate edges.

Not copied to Neo4j: commit_files.patch (large; it stays in Postgres for the LLM).
llm_data (commits and pull_requests): if it holds a JSON object it is flattened to llm_summary, llm_task, llm_category, ...
          otherwise the raw text is stored as llm_data. Rows with no llm_data get no llm_* props.

Setup
  pip install "psycopg[binary]" neo4j python-dotenv

Env vars (or .env): PG_DSN, NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD,
                    NEO4J_DATABASE (default "neo4j"), PG_SCHEMA (default "public")

Usage
  python sync_github_graph.py --dry-run          # counts + Aura Free limit check, no changes
  python sync_github_graph.py                    # full sync
  python sync_github_graph.py --only commits     # refresh just commit nodes (e.g. new llm_data)
  python sync_github_graph.py --only pull_requests,pr_reviewed,pr_commented   # just PR data
  python sync_github_graph.py --wipe             # delete ALL Neo4j data, then full sync
"""

from __future__ import annotations

import argparse
import datetime as dt
import decimal
import json
import os
import sys
import uuid
from pathlib import Path

import psycopg
from neo4j import GraphDatabase
from psycopg import sql
from psycopg.rows import dict_row

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"  # backend/.env


def load_env() -> None:
    """
    Read backend/.env into the environment. Settings already set in the terminal win.
    Called when the script runs, not on import, so tests never pick up real keys.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # python-dotenv is optional: plain environment variables still work
        return
    load_dotenv(ENV_FILE, override=False)


AURA_FREE_NODE_LIMIT = 200_000
AURA_FREE_REL_LIMIT = 400_000

# --------------------------------------------------------------------------- #
# Definitions
# --------------------------------------------------------------------------- #
# name -> (label, SELECT). The "id" column becomes pg_id; all other columns become properties.
NODE_STEPS = {
    "users": ("User", "SELECT * FROM users"),
    "repositories": ("Repository", "SELECT * FROM repositories"),
    "commits": ("Commit", "SELECT * FROM commits"),
    "files": ("File", "SELECT * FROM files"),
    "pull_requests": ("PullRequest", "SELECT * FROM pull_requests"),
}

# name -> (from_label, rel_type, to_label, SELECT). SELECT must return from_id and to_id;
# every other returned column becomes a relationship property.
REL_STEPS = {
    "owns": (
        "User", "OWNS", "Repository",
        "SELECT owner_id AS from_id, id AS to_id FROM repositories",
    ),
    "contributes": (
        "User", "CONTRIBUTES_TO", "Repository",
        "SELECT user_id AS from_id, repository_id AS to_id, contributions "
        "FROM repository_contributors",
    ),
    "authored": (
        "User", "AUTHORED", "Commit",
        "SELECT author_id AS from_id, id AS to_id FROM commits WHERE author_id IS NOT NULL",
    ),
    "commit_in": (
        "Commit", "IN", "Repository",
        "SELECT id AS from_id, repository_id AS to_id FROM commits",
    ),
    "parent": (
        "Commit", "PARENT", "Commit",
        # parent_sha is not a foreign key, so match it within the same repository.
        # Parents that were never ingested (shallow history) simply produce no row.
        "SELECT cp.commit_id AS from_id, p.id AS to_id, cp.position AS position "
        "FROM commit_parents cp "
        "JOIN commits c ON c.id = cp.commit_id "
        "JOIN commits p ON p.repository_id = c.repository_id AND p.sha = cp.parent_sha",
    ),
    "modifies": (
        "Commit", "MODIFIES", "File",
        "SELECT commit_id AS from_id, file_id AS to_id, status, additions, deletions, "
        "previous_filename FROM commit_files",   # patch deliberately excluded
    ),
    "file_in": (
        "File", "IN", "Repository",
        "SELECT id AS from_id, repository_id AS to_id FROM files",
    ),
    "pr_opened": (
        "User", "OPENED", "PullRequest",
        "SELECT author_id AS from_id, id AS to_id FROM pull_requests WHERE author_id IS NOT NULL",
    ),
    "pr_in": (
        "PullRequest", "IN", "Repository",
        "SELECT id AS from_id, repository_id AS to_id FROM pull_requests",
    ),
    "pr_includes": (
        "PullRequest", "INCLUDES", "Commit",
        # pull_request_commits.sha is not a foreign key: match within the PR's repository.
        # Commits that were never ingested (force-pushed, outside the date range, squash/rebase
        # merges) simply produce no row.
        "SELECT prc.pull_request_id AS from_id, c.id AS to_id "
        "FROM pull_request_commits prc "
        "JOIN pull_requests pr ON pr.id = prc.pull_request_id "
        "JOIN commits c ON c.repository_id = pr.repository_id AND c.sha = prc.sha",
    ),
    "pr_merged_as": (
        "PullRequest", "MERGED_AS", "Commit",
        "SELECT pr.id AS from_id, c.id AS to_id "
        "FROM pull_requests pr "
        "JOIN commits c ON c.repository_id = pr.repository_id AND c.sha = pr.merge_commit_sha "
        "WHERE pr.merge_commit_sha IS NOT NULL",
    ),
    "pr_reviewed": (
        "User", "REVIEWED", "PullRequest",
        "SELECT id AS pg_id, reviewer_id AS from_id, pull_request_id AS to_id, "
        "state, body, commit_sha, submitted_at, html_url "
        "FROM pull_request_reviews WHERE reviewer_id IS NOT NULL",
    ),
    "pr_commented": (
        "User", "COMMENTED_ON", "PullRequest",
        "SELECT id AS pg_id, author_id AS from_id, pull_request_id AS to_id, "
        "kind, path, body, review_id, created_at, html_url "
        "FROM pull_request_comments WHERE author_id IS NOT NULL",
    ),
}

# Relationships that can repeat between the same two nodes (many reviews / comments by one user
# on one PR) are MERGEd on a relationship `pg_id` instead of on the endpoints alone. Their SELECT
# must return a `pg_id` column.
KEYED_RELS = {"pr_reviewed", "pr_commented"}

# Extra indexes for retrieval (pg_id uniqueness constraints are created automatically).
INDEXES = [
    ("User", "login"),
    ("Repository", "full_name"),
    ("Commit", "sha"),
    ("File", "path"),
    ("PullRequest", "number"),
]

# Used only for --dry-run estimates: (description, count SQL)
COUNTS = {
    "nodes": "SELECT (SELECT count(*) FROM users) + (SELECT count(*) FROM repositories) "
             "+ (SELECT count(*) FROM commits) + (SELECT count(*) FROM files) "
             "+ (SELECT count(*) FROM pull_requests)",
    "rels": "SELECT (SELECT count(*) FROM repositories) + (SELECT count(*) FROM repository_contributors) "
            "+ (SELECT count(*) FROM commits WHERE author_id IS NOT NULL) + (SELECT count(*) FROM commits) "
            "+ (SELECT count(*) FROM commit_parents) + (SELECT count(*) FROM commit_files) "
            "+ (SELECT count(*) FROM files) "
            # pull requests: IN + OPENED + INCLUDES + MERGED_AS + REVIEWED + COMMENTED_ON
            # (INCLUDES is an upper bound: commits not in the database are skipped)
            "+ (SELECT count(*) FROM pull_requests) "
            "+ (SELECT count(*) FROM pull_requests WHERE author_id IS NOT NULL) "
            "+ (SELECT count(*) FROM pull_request_commits) "
            "+ (SELECT count(*) FROM pull_requests WHERE merge_commit_sha IS NOT NULL) "
            "+ (SELECT count(*) FROM pull_request_reviews WHERE reviewer_id IS NOT NULL) "
            "+ (SELECT count(*) FROM pull_request_comments WHERE author_id IS NOT NULL)",
}

STEP_ORDER = list(NODE_STEPS) + list(REL_STEPS)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def q(name: str) -> str:
    """Backtick-quote a Cypher identifier (needed for e.g. the relationship type `IN`)."""
    return "`" + name.replace("`", "``") + "`"


PRIMITIVES = (bool, int, float, str)


def clean(v):
    """Convert a Postgres value into something Neo4j can store as a property."""
    if v is None or isinstance(v, PRIMITIVES):
        return v
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, dt.datetime):
        return v.astimezone(dt.timezone.utc) if v.tzinfo else v
    if isinstance(v, dt.date):
        return v
    if isinstance(v, (bytes, bytearray, memoryview)):
        return None
    if isinstance(v, dict):
        return json.dumps(v, default=str)
    if isinstance(v, (list, tuple)):
        items = [clean(x) for x in v]
        if not items:
            return items
        uniform = None not in items and len({type(x) for x in items}) == 1
        return items if uniform and isinstance(items[0], PRIMITIVES) else json.dumps(v, default=str)
    return str(v)


def llm_props(raw) -> dict:
    """Flatten commits.llm_data (TEXT, ideally JSON) into llm_* properties."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, (dict, list)):      # JSONB column: psycopg already parsed it
        data = raw
    else:                                  # TEXT column: try to parse it
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {"llm_data": str(raw)}
    if not isinstance(data, dict):
        return {"llm_data": json.dumps(data, default=str)}
    out = {}
    for k, v in data.items():
        v = clean(v)
        if v is not None:
            out[f"llm_{k}"] = v
    return out


def stream(conn, name: str, query: str, batch: int):
    """Yield batches of dict rows via a server-side cursor (constant memory)."""
    with conn.cursor(name=f"cur_{name}", row_factory=dict_row) as cur:
        cur.execute(query)
        while True:
            rows = cur.fetchmany(batch)
            if not rows:
                return
            yield rows


def run(session, cypher: str, rows: list[dict]):
    return session.execute_write(lambda tx: tx.run(cypher, rows=rows).consume())


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
def sync_nodes(conn, session, name: str, batch: int, steps=None):
    """steps lets another source (sync_jira_graph.py) reuse this with its own definitions."""
    label, query = (steps or NODE_STEPS)[name]
    cypher = f"UNWIND $rows AS row MERGE (n:{q(label)} {{pg_id: row.pg_id}}) SET n += row.props"
    total = 0
    for rows in stream(conn, name, query, batch):
        payload = []
        for r in rows:
            props = {}
            for k, v in r.items():
                if k == "id":
                    continue
                if k == "llm_data":
                    props.update(llm_props(v))
                    continue
                v = clean(v)
                if v is not None:
                    props[k] = v
            payload.append({"pg_id": r["id"], "props": props})
        run(session, cypher, payload)
        total += len(payload)
    print(f"  nodes  :{label:<11} {total:>9,} rows")


def sync_rels(conn, session, name: str, batch: int, steps=None, keyed_rels=None):
    from_label, rel, to_label, query = (steps or REL_STEPS)[name]
    keyed = name in (KEYED_RELS if keyed_rels is None else keyed_rels)
    # Keyed rels carry their own pg_id so several parallel edges between the same two nodes
    # (e.g. multiple reviews by one user on one PR) stay distinct.
    merge_pattern = (
        f"MERGE (a)-[r:{q(rel)} {{pg_id: row.pg_id}}]->(b)" if keyed
        else f"MERGE (a)-[r:{q(rel)}]->(b)"
    )
    cypher = (
        f"UNWIND $rows AS row "
        f"MATCH (a:{q(from_label)} {{pg_id: row.from_id}}) "
        f"MATCH (b:{q(to_label)} {{pg_id: row.to_id}}) "
        f"{merge_pattern} SET r += row.props"
    )
    skip = ("from_id", "to_id", "pg_id")
    seen = created = 0
    for rows in stream(conn, name, query, batch):
        payload = []
        for r in rows:
            props = {k: clean(v) for k, v in r.items() if k not in skip}
            item = {
                "from_id": r["from_id"],
                "to_id": r["to_id"],
                "props": {k: v for k, v in props.items() if v is not None},
            }
            if keyed:
                item["pg_id"] = r["pg_id"]
            payload.append(item)
        summary = run(session, cypher, payload)
        seen += len(payload)
        created += summary.counters.relationships_created
    print(f"  rels   (:{from_label})-[:{rel}]->(:{to_label})  {seen:>9,} rows, {created:,} new")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Sync the GitHub/RAG Postgres schema into Neo4j.")
    ap.add_argument("--only", help=f"comma-separated steps to run. Choices: {', '.join(STEP_ORDER)}")
    ap.add_argument("--batch-size", type=int, default=1000)
    ap.add_argument("--wipe", action="store_true", help="delete ALL data in the Neo4j database first")
    ap.add_argument("--dry-run", action="store_true", help="show counts and exit")
    args = ap.parse_args()
    load_env()

    def need(var: str) -> str:
        val = os.environ.get(var)
        if not val:
            sys.exit(f"Missing required environment variable: {var}")
        return val

    steps = STEP_ORDER
    if args.only:
        steps = [s.strip() for s in args.only.split(",") if s.strip()]
        bad = [s for s in steps if s not in STEP_ORDER]
        if bad:
            sys.exit(f"Unknown step(s): {', '.join(bad)}. Choices: {', '.join(STEP_ORDER)}")
        steps = [s for s in STEP_ORDER if s in steps]  # keep nodes-before-relationships order

    schema = os.environ.get("PG_SCHEMA", "public")

    with psycopg.connect(need("PG_DSN")) as conn:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))

        with conn.cursor() as cur:
            nodes = cur.execute(COUNTS["nodes"]).fetchone()[0]
            rels = cur.execute(COUNTS["rels"]).fetchone()[0]
            parents_total = cur.execute("SELECT count(*) FROM commit_parents").fetchone()[0]
            parents_linked = cur.execute(
                "SELECT count(*) FROM commit_parents cp "
                "JOIN commits c ON c.id = cp.commit_id "
                "JOIN commits p ON p.repository_id = c.repository_id AND p.sha = cp.parent_sha"
            ).fetchone()[0]
            llm_pending = cur.execute("SELECT count(*) FROM commits WHERE llm_data IS NULL").fetchone()[0]
            pr_commits_total = cur.execute("SELECT count(*) FROM pull_request_commits").fetchone()[0]
            pr_commits_linked = cur.execute(
                "SELECT count(*) FROM pull_request_commits prc "
                "JOIN pull_requests pr ON pr.id = prc.pull_request_id "
                "JOIN commits c ON c.repository_id = pr.repository_id AND c.sha = prc.sha"
            ).fetchone()[0]
            pr_llm_pending = cur.execute(
                "SELECT count(*) FROM pull_requests WHERE llm_data IS NULL"
            ).fetchone()[0]

        print(f"Postgres schema '{schema}': ~{nodes:,} nodes, ~{rels:,} relationships to create")
        print(f"  commit parents resolvable: {parents_linked:,} of {parents_total:,} "
              f"(the rest point at commits not in the database and are skipped)")
        print(f"  commits still waiting for llm_data: {llm_pending:,}")
        print(f"  PR commits resolvable: {pr_commits_linked:,} of {pr_commits_total:,} "
              f"(squash/rebase-merged PRs link through MERGED_AS instead)")
        print(f"  pull requests still waiting for llm_data: {pr_llm_pending:,}")
        if nodes > AURA_FREE_NODE_LIMIT or rels > AURA_FREE_REL_LIMIT:
            print(f"  WARNING: exceeds AuraDB Free limits "
                  f"({AURA_FREE_NODE_LIMIT:,} nodes / {AURA_FREE_REL_LIMIT:,} relationships).")
        if args.dry_run:
            return

        driver = GraphDatabase.driver(
            need("NEO4J_URI"), auth=(need("NEO4J_USERNAME"), need("NEO4J_PASSWORD"))
        )
        driver.verify_connectivity()

        with driver, driver.session(database=os.environ.get("NEO4J_DATABASE", "neo4j")) as session:
            if args.wipe:
                print("Wiping Neo4j database...")
                session.run(
                    "MATCH (n) CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS"
                ).consume()

            # constraints + indexes (idempotent)
            for label in {lbl for lbl, _ in NODE_STEPS.values()}:
                session.run(
                    f"CREATE CONSTRAINT {q('uniq_' + label + '_pg_id')} IF NOT EXISTS "
                    f"FOR (n:{q(label)}) REQUIRE n.pg_id IS UNIQUE"
                ).consume()
            for label, prop in INDEXES:
                session.run(
                    f"CREATE INDEX {q(f'idx_{label}_{prop}')} IF NOT EXISTS "
                    f"FOR (n:{q(label)}) ON (n.{prop})"
                ).consume()

            print("Syncing...")
            for step in steps:
                if step in NODE_STEPS:
                    sync_nodes(conn, session, step, args.batch_size)
                else:
                    sync_rels(conn, session, step, args.batch_size)

    print("Done.")


if __name__ == "__main__":
    main()