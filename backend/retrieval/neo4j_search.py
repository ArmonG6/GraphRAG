"""Real topic search on the team's Neo4j graph (used when RETRIEVAL_BACKEND=neo4j).

The team's graph (Gavin's tables, copied to Neo4j by Armon's sync) has
  (:User)-[:AUTHORED]->(:Commit)-[:MODIFIES]->(:File)   (:Commit)-[:IN]->(:Repository)
plus Commit.embedding, searched through the commit_embedding vector index.
This module fills the CommitHit contract from it:
  contributor_id  "github:<GitHub user id>" when the commit is linked to a GitHub account,
                  "email:<address>" when it is not (the name is still shown)
  file_key        "<owner/repo>:<path>"
  component_key   "<owner/repo>:<top-level folder>"; files at the repo root belong to "(root)"
                  (retrieval/components.py, the rule the expertise scores use too)
Merge commits (2+ parents) are skipped: they repeat other commits' work and credit the merger.
"""

import logging
import time
from datetime import date, datetime, timezone
from typing import Any, Sequence

from langchain_core.embeddings import Embeddings
from neo4j import READ_ACCESS, Driver

from app.llm.embedding_provider import get_embedder
from ingestion.neo4j_setup import INDEX_NAME
from retrieval.backend import get_graph_driver
from retrieval.components import component_keys
from retrieval import scope
from retrieval.models import CommitHit, CommitRef
from retrieval.people import contributor_for
from retrieval.period import start_of

log = logging.getLogger(__name__)

OVERFETCH = 4          # filters run after the vector search, so ask for more candidates than needed
MIN_CANDIDATES = 20
MAX_CANDIDATES = 200

# CYPHER 25: SEARCH needs it; the local Neo4j defaults to Cypher 5 (Aura defaults to 25).
SEARCH_COMMITS = f"""CYPHER 25
MATCH (c:Commit)
  SEARCH c IN (VECTOR INDEX {INDEX_NAME} FOR $vector LIMIT $k) SCORE AS score
WITH c, score WHERE count {{ (c)-[:PARENT]->() }} <= 1
MATCH (c)-[:IN]->(r:Repository)
WHERE ($repo IS NULL OR r.full_name = $repo) AND ($repos IS NULL OR r.full_name IN $repos)
OPTIONAL MATCH (u:User)-[:AUTHORED]->(c)
OPTIONAL MATCH (c)-[:MODIFIES]->(f:File)
WITH c, score, r, u, collect(f.path) AS paths
RETURN c.sha AS sha, r.full_name AS repo, c.message AS message, c.llm_summary AS summary,
       c.committed_at AS committed_at, c.additions AS additions, c.deletions AS deletions,
       c.author_name AS author_name, c.author_email AS author_email, c.embedding_model AS embedding_model,
       u.pg_id AS user_id, u.login AS login, u.name AS user_name, u.type AS user_type,
       paths, score
ORDER BY score DESC
"""


# With a time limit the vector index can't be used: it returns the closest commits from all
# history, and a short period would usually have none among them. So every commit is scored
# directly (the same 0-1 scale as the index), and those inside the period are kept, but only
# if they clear a bar set by the topic itself: halfway between the typical commit's score
# and the best one's. Without the bar, the closest commits in a quiet period always "match",
# however unrelated: on todocheck the last year holds just two README sponsor commits, which
# rank 34th to 181st of 184 for real topics. Scores differ from topic to topic (most commits
# score about 0.52 against "pizza delivery" but 0.67 against "issue tracker validation"),
# so a fixed cut-off would not work.
SEARCH_COMMITS_IN_PERIOD = """
MATCH (c:Commit)-[:IN]->(r:Repository)
WHERE c.embedding IS NOT NULL AND ($repo IS NULL OR r.full_name = $repo)
  AND ($repos IS NULL OR r.full_name IN $repos)
  AND count { (c)-[:PARENT]->() } <= 1
WITH c, r, vector.similarity.cosine(c.embedding, $vector) AS score
WITH collect({c: c, r: r, score: score}) AS scored, max(score) AS best, percentileCont(score, 0.5) AS typical
UNWIND scored AS x
WITH x.c AS c, x.r AS r, x.score AS score, (best + typical) / 2 AS bar
WHERE score >= bar
  AND ($since IS NULL OR c.committed_at >= $since)
  AND ($until IS NULL OR c.committed_at < $until)
WITH c, r, score ORDER BY score DESC LIMIT $k
OPTIONAL MATCH (u:User)-[:AUTHORED]->(c)
OPTIONAL MATCH (c)-[:MODIFIES]->(f:File)
WITH c, score, r, u, collect(f.path) AS paths
RETURN c.sha AS sha, r.full_name AS repo, c.message AS message, c.llm_summary AS summary,
       c.committed_at AS committed_at, c.additions AS additions, c.deletions AS deletions,
       c.author_name AS author_name, c.author_email AS author_email, c.embedding_model AS embedding_model,
       u.pg_id AS user_id, u.login AS login, u.name AS user_name, u.type AS user_type,
       paths, score
ORDER BY score DESC
"""


class EmbeddingModelMismatch(RuntimeError):
    """The commits were embedded with a different model than the one configured for search."""


# --- Mapping the team's graph onto the contract ----------------------------------------

def to_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if hasattr(value, "to_native"):  # neo4j.time.DateTime
        value = value.to_native()
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _commit_fields(row: dict[str, Any]) -> dict[str, Any] | None:
    committed_at = to_datetime(row.get("committed_at"))
    if not row.get("sha") or committed_at is None:
        return None
    repo = row["repo"]
    paths = sorted(p.replace("\\", "/") for p in (row.get("paths") or []))
    return {
        "sha": row["sha"],
        "repo": repo,
        "message": row.get("message") or "",
        "summary": row.get("summary") or None,
        "committed_at": committed_at,
        "author": contributor_for(row),
        "additions": max(int(row.get("additions") or 0), 0),
        "deletions": max(int(row.get("deletions") or 0), 0),
        "file_keys": [f"{repo}:{p}" for p in paths],
        "component_keys": component_keys(repo, paths),
    }


def to_commit_ref(row: dict[str, Any]) -> CommitRef | None:
    """One commit row (the columns SEARCH_COMMITS returns, without score) -> CommitRef, or None if incomplete."""
    fields = _commit_fields(row)
    return CommitRef(**fields) if fields else None


def to_commit_hit(row: dict[str, Any]) -> CommitHit | None:
    """One search result row -> CommitHit. Returns None for a row too incomplete to show."""
    fields = _commit_fields(row)
    if fields is None:
        return None
    return CommitHit(**fields, similarity=min(max(float(row["score"]), 0.0), 1.0))  # guard against 1.0000001


def _split_component(component: str | None, repo: str | None) -> tuple[str | None, str | None]:
    """'issuetracker', 'issuetracker/' or 'owner/repo:issuetracker' -> (repo, folder)."""
    if not component:
        return repo, None
    component = component.strip().strip("/")
    if ":" in component:
        component_repo, folder = component.split(":", 1)
        return repo or component_repo, folder.strip("/") or None
    return repo, component or None


# --- The search ------------------------------------------------------------------------

def search_commits(
    topic: str,
    repo: str | None = None,
    component: str | None = None,
    limit: int = 10,
    *,
    repos: Sequence[str] | None = None,
    since: date | None = None,
    until: date | None = None,
    driver: Driver | None = None,
    embedder: Embeddings | None = None,
) -> list[CommitHit]:
    """Embed `topic`, find the closest commits, and return them as CommitHits.

    Without a time limit this uses the vector index. With `since` and/or `until` it keeps only
    commits from that period that clearly match the topic (see SEARCH_COMMITS_IN_PERIOD).
    `repos` limits the search to the selected repositories; a component key naming another
    repository finds nothing.
    """
    if not topic or not topic.strip() or limit < 1:
        return []
    timed = since is not None or until is not None
    repo, folder = _split_component(component, repo)
    selected = scope.allowed(repo, repos)
    if repo is not None and selected is not None and repo not in selected:
        log.info("   %s is not one of the selected repositories; no search", repo)
        return []
    embedder = embedder or get_embedder()
    start = time.perf_counter()
    vector = embedder.embed_query(topic.strip())
    log.info("   embedded the topic with %s (%.2fs)", getattr(embedder, "model", "the embedder"), time.perf_counter() - start)
    k = min(max(limit * OVERFETCH, MIN_CANDIDATES), MAX_CANDIDATES)

    driver = driver or get_graph_driver()
    start = time.perf_counter()
    query, params = SEARCH_COMMITS, {
        "vector": vector, "k": k, "repo": repo, "repos": list(selected) if selected else None,
    }
    if timed:
        query, params = SEARCH_COMMITS_IN_PERIOD, params | {"since": start_of(since), "until": start_of(until)}
    with driver.session(default_access_mode=READ_ACCESS) as session:
        rows = session.execute_read(lambda tx: [record.data() for record in tx.run(query, **params)])
    searched = time.perf_counter() - start

    stored = {row["embedding_model"] for row in rows if row.get("embedding_model")}
    model = getattr(embedder, "model", None)
    if stored and stored != {model}:
        raise EmbeddingModelMismatch(
            f"Commits were embedded with {sorted(stored)}, but search is using {model!r}. "
            "Set EMBEDDING_PROVIDER / EMBEDDING_MODEL to match, or re-run the embedding job."
        )

    hits = [hit for hit in map(to_commit_hit, rows) if hit is not None]
    if folder:
        hits = [h for h in hits if any(key.split(":", 1)[-1] == folder for key in h.component_keys)]
    kind = "search inside the time limit" if timed else "vector search"
    log.info("   Neo4j %s: %d candidates, kept the best %d (%.2fs)", kind, len(rows), min(len(hits), limit), searched)
    return hits[:limit]
