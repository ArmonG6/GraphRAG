"""Real topic search on the team's Neo4j graph (used when RETRIEVAL_BACKEND=neo4j).

The team's graph (Gavin's tables, copied to Neo4j by Armon's sync) has
  (:User)-[:AUTHORED]->(:Commit)-[:MODIFIES]->(:File)   (:Commit)-[:IN]->(:Repository)
plus Commit.embedding, searched through the commit_embedding vector index.
This module fills the CommitHit contract from it:
  contributor_id  "github:<GitHub user id>" when the commit is linked to a GitHub account,
                  "email:<address>" when it is not (the name is still shown)
  file_key        "<owner/repo>:<path>"
  component_key   "<owner/repo>:<top-level folder>"; files at the repo root have no component
Merge commits (2+ parents) are skipped: they repeat other commits' work and credit the merger.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Any

from langchain_core.embeddings import Embeddings
from neo4j import READ_ACCESS, Driver

from app.llm.embedding_provider import get_embedder
from ingestion.neo4j_setup import INDEX_NAME
from retrieval.backend import get_graph_driver
from retrieval.models import CommitHit, ContributorRef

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
WHERE $repo IS NULL OR r.full_name = $repo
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

def top_folder(path: str) -> str | None:
    """'issuetracker/internal/jira/jira.go' -> 'issuetracker'; 'README.md' -> None (repo root)."""
    path = path.replace("\\", "/").strip("/")
    return path.split("/", 1)[0] if "/" in path else None


def component_keys(repo: str, paths: list[str]) -> list[str]:
    return sorted({f"{repo}:{folder}" for folder in map(top_folder, paths) if folder})


def contributor_for(row: dict[str, Any]) -> ContributorRef:
    """Linked GitHub user if there is one, otherwise the raw git author (identified by email)."""
    if row.get("user_id") is not None:
        login = row.get("login")
        return ContributorRef(
            contributor_id=f"github:{row['user_id']}",
            display_name=row.get("user_name") or login or row.get("author_name") or "Unknown author",
            github_login=login,
            is_bot=row.get("user_type") == "Bot" or (login or "").endswith("[bot]"),
        )
    email = (row.get("author_email") or "").strip().lower()
    name = (row.get("author_name") or "").strip()
    return ContributorRef(
        contributor_id=f"email:{email}" if email else f"name:{name or 'unknown'}",
        display_name=name or email or "Unknown author",
        github_login=None,
        is_bot=name.endswith("[bot]"),
    )


def _to_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if hasattr(value, "to_native"):  # neo4j.time.DateTime
        value = value.to_native()
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def to_commit_hit(row: dict[str, Any]) -> CommitHit | None:
    """One search result row -> CommitHit. Returns None for a row too incomplete to show."""
    committed_at = _to_datetime(row.get("committed_at"))
    if not row.get("sha") or committed_at is None:
        return None
    repo = row["repo"]
    paths = sorted(p.replace("\\", "/") for p in (row.get("paths") or []))
    return CommitHit(
        sha=row["sha"],
        repo=repo,
        message=row.get("message") or "",
        summary=row.get("summary") or None,
        committed_at=committed_at,
        author=contributor_for(row),
        additions=max(int(row.get("additions") or 0), 0),
        deletions=max(int(row.get("deletions") or 0), 0),
        file_keys=[f"{repo}:{p}" for p in paths],
        component_keys=component_keys(repo, paths),
        similarity=min(max(float(row["score"]), 0.0), 1.0),  # guard against 1.0000001
    )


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
    driver: Driver | None = None,
    embedder: Embeddings | None = None,
) -> list[CommitHit]:
    """Embed `topic`, find the closest commits in the vector index, and return them as CommitHits."""
    if not topic or not topic.strip() or limit < 1:
        return []
    repo, folder = _split_component(component, repo)
    embedder = embedder or get_embedder()
    start = time.perf_counter()
    vector = embedder.embed_query(topic.strip())
    log.info("   embedded the topic with %s (%.2fs)", getattr(embedder, "model", "the embedder"), time.perf_counter() - start)
    k = min(max(limit * OVERFETCH, MIN_CANDIDATES), MAX_CANDIDATES)

    driver = driver or get_graph_driver()
    start = time.perf_counter()
    with driver.session(default_access_mode=READ_ACCESS) as session:
        rows = session.execute_read(
            lambda tx: [record.data() for record in tx.run(SEARCH_COMMITS, vector=vector, k=k, repo=repo)]
        )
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
    log.info("   Neo4j vector search: %d candidates, kept the best %d (%.2fs)", len(rows), min(len(hits), limit), searched)
    return hits[:limit]
