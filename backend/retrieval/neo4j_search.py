"""Real topic search on the team's Neo4j graph (used when RETRIEVAL_BACKEND=neo4j).

The team's graph (Gavin's tables, copied to Neo4j by Armon's sync) has
  (:User)-[:AUTHORED]->(:Commit)-[:MODIFIES]->(:File)   (:Commit)-[:IN]->(:Repository)
plus Commit.embedding and PullRequest.embedding, searched through the commit_embedding and
pull_request_embedding vector indexes. This module fills the CommitHit and PullRequestHit
contracts from it:
  contributor_id  "github:<GitHub user id>" when the commit is linked to a GitHub account,
                  "email:<address>" when it is not (the name is still shown)
  file_key        "<owner/repo>:<path>"
  component_key   "<owner/repo>:<top-level folder>"; files at the repo root belong to "(root)"
                  (retrieval/components.py, the rule the expertise scores use too)
Merge commits (2+ parents) are skipped: they repeat other commits' work and credit the merger.
A pull request's reviewers leave out its author (GitHub records the author's replies to review
comments as reviews of their own) and bots.
"""

import logging
import time
from datetime import date, datetime, timezone
from typing import Any, Sequence

from langchain_core.embeddings import Embeddings
from neo4j import READ_ACCESS, Driver
from neo4j.exceptions import ClientError

from app.llm.embedding_provider import get_embedder
from ingestion.neo4j_setup import INDEX_NAME, PR_INDEX_NAME
from retrieval.backend import get_graph_driver
from retrieval.components import component_keys
from retrieval import scope
from retrieval.models import CommitHit, CommitRef, PullRequestHit, ReviewerRef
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


# What each matched pull request carries, after its own MATCH ... WITH p, r, score:
#   its author; its reviews, oldest first, leaving out the author's own replies and bots;
#   the commits it became (MERGED_AS) or contained (INCLUDES), and the files of those that are not
#   merge commits, for its components (the rule the expertise scores use for pull requests).
_PR_DETAILS = """
OPTIONAL MATCH (a:User)-[:OPENED]->(p)
CALL (p, a) {
  OPTIONAL MATCH (v:User)-[rv:REVIEWED]->(p)
  WHERE (a IS NULL OR v <> a)
    AND coalesce(v.type, 'User') <> 'Bot' AND NOT coalesce(v.login, '') ENDS WITH '[bot]'
  WITH v, rv ORDER BY rv.submitted_at
  RETURN collect(CASE WHEN v IS NOT NULL THEN {user_id: v.pg_id, login: v.login, user_name: v.name,
                 user_type: v.type, state: rv.state, submitted_at: rv.submitted_at} END) AS reviews
}
CALL (p) {
  // by name, not [:MERGED_AS|INCLUDES]: a squash-merging repository has no INCLUDES at all, and
  // naming a relationship type the database has never seen makes Neo4j log a warning on every search
  OPTIONAL MATCH (p)-[link]->(c:Commit) WHERE type(link) IN ['MERGED_AS', 'INCLUDES']
  OPTIONAL MATCH (c)-[:MODIFIES]->(f:File) WHERE count { (c)-[:PARENT]->() } <= 1
  RETURN collect(DISTINCT c.sha) AS shas, collect(DISTINCT f.path) AS paths
}
RETURN r.full_name AS repo, p.number AS number, p.title AS title, p.llm_summary AS summary,
       p.created_at AS created_at, p.merged_at AS merged_at, p.embedding_model AS embedding_model,
       a.pg_id AS user_id, a.login AS login, a.name AS user_name, a.type AS user_type,
       reviews, shas, paths, score
ORDER BY score DESC
"""

SEARCH_PRS = f"""CYPHER 25
MATCH (p:PullRequest)
  SEARCH p IN (VECTOR INDEX {PR_INDEX_NAME} FOR $vector LIMIT $k) SCORE AS score
MATCH (p)-[:IN]->(r:Repository)
WHERE ($repo IS NULL OR r.full_name = $repo) AND ($repos IS NULL OR r.full_name IN $repos)
WITH p, r, score
""" + _PR_DETAILS

# Inside a time limit, as SEARCH_COMMITS_IN_PERIOD does for commits: score every pull request,
# then keep those opened in the period that clear the topic's own bar.
SEARCH_PRS_IN_PERIOD = """CYPHER 25
MATCH (p:PullRequest)-[:IN]->(r:Repository)
WHERE p.embedding IS NOT NULL AND ($repo IS NULL OR r.full_name = $repo)
  AND ($repos IS NULL OR r.full_name IN $repos)
WITH p, r, vector.similarity.cosine(p.embedding, $vector) AS score
WITH collect({p: p, r: r, score: score}) AS scored, max(score) AS best, percentileCont(score, 0.5) AS typical
UNWIND scored AS x
WITH x.p AS p, x.r AS r, x.score AS score, (best + typical) / 2 AS bar
WHERE score >= bar
  AND ($since IS NULL OR p.created_at >= $since)
  AND ($until IS NULL OR p.created_at < $until)
WITH p, r, score ORDER BY score DESC LIMIT $k
""" + _PR_DETAILS

REVIEW_STATES = {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"}


class EmbeddingModelMismatch(RuntimeError):
    """The summaries were embedded with a different model than the one configured for search."""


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
    return CommitHit(**fields, similarity=_similarity(row))


def _similarity(row: dict[str, Any]) -> float:
    return min(max(float(row["score"]), 0.0), 1.0)  # guard against 1.0000001


def _reviewer(review: dict[str, Any]) -> ReviewerRef | None:
    if review.get("user_id") is None or review.get("state") not in REVIEW_STATES:
        return None
    person = contributor_for(review)
    return ReviewerRef(**person.model_dump(), state=review["state"],
                       submitted_at=to_datetime(review.get("submitted_at")))


def to_pr_hit(row: dict[str, Any]) -> PullRequestHit | None:
    """One pull request search row -> PullRequestHit. Returns None for a row too incomplete to show."""
    created_at = to_datetime(row.get("created_at"))
    if row.get("number") is None or not row.get("repo") or created_at is None:
        return None
    repo = row["repo"]
    paths = sorted(p.replace("\\", "/") for p in (row.get("paths") or []))
    reviewers = [r for r in map(_reviewer, row.get("reviews") or []) if r is not None]
    return PullRequestHit(
        pr_key=f"{repo}#{int(row['number'])}",
        repo=repo,
        number=int(row["number"]),
        title=row.get("title") or "",
        summary=row.get("summary") or None,
        created_at=created_at,
        merged_at=to_datetime(row.get("merged_at")),
        author=contributor_for(row),
        reviewers=reviewers,
        commit_shas=sorted(row.get("shas") or []),
        component_keys=component_keys(repo, paths),
        similarity=_similarity(row),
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

def _search(what: str, topic: str, repo: str | None, limit: int, queries: tuple[str, str], *,
            repos: Sequence[str] | None = None,
            since: date | None, until: date | None, driver: Driver | None,
            embedder: Embeddings | None) -> list[dict[str, Any]]:
    """Embed `topic` and run the search: queries[0] over all history, queries[1] inside a time limit.

    Raises EmbeddingModelMismatch when the stored vectors came from a different model than the
    one embedding the topic.
    """
    timed = since is not None or until is not None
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
    query, params = queries[0], {
        "vector": vector, "k": k, "repo": repo, "repos": list(selected) if selected else None,
    }
    if timed:
        query, params = queries[1], params | {"since": start_of(since), "until": start_of(until)}
    try:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            rows = session.execute_read(lambda tx: [record.data() for record in tx.run(query, **params)])
    except ClientError as error:
        if _missing_index(error):
            # A graph from before the index existed, or one the setup has not seen: no hits is
            # the honest answer, not a failed question.
            log.warning("   no %s vector index in the graph yet; run python -m ingestion.neo4j_setup", what)
            return []
        raise
    kind = "search inside the time limit" if timed else "vector search"
    log.info("   Neo4j %s of %s: %d candidates (%.2fs)", kind, what, len(rows), time.perf_counter() - start)

    stored = {row["embedding_model"] for row in rows if row.get("embedding_model")}
    model = getattr(embedder, "model", None)
    if stored and stored != {model}:
        raise EmbeddingModelMismatch(
            f"{what.capitalize()} were embedded with {sorted(stored)}, but search is using {model!r}. "
            "Set EMBEDDING_PROVIDER / EMBEDDING_MODEL to match, or re-embed them "
            "(python -m ingestion.embed_summaries --redo)."
        )
    return rows


def _missing_index(error: Exception) -> bool:
    """True for "this graph has no such vector index", which is a setup step, not a failure."""
    message = str(error).lower()
    return "index" in message and ("does not exist" in message or "indexnotfound" in message)


def _in_folder(hits: list, folder: str | None) -> list:
    if not folder:
        return hits
    return [h for h in hits if any(key.split(":", 1)[-1] == folder for key in h.component_keys)]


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
    repo, folder = _split_component(component, repo)
    rows = _search("commits", topic, repo, limit, (SEARCH_COMMITS, SEARCH_COMMITS_IN_PERIOD),
                   repos=repos, since=since, until=until, driver=driver, embedder=embedder)
    hits = _in_folder([hit for hit in map(to_commit_hit, rows) if hit is not None], folder)
    return hits[:limit]


def search_prs(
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
) -> list[PullRequestHit]:
    """Embed `topic`, find the closest pull requests, and return them with their reviewers.

    Pull requests that were not merged are included (PullRequestHit.merged_at is None). With a
    component, only pull requests that changed files in it are kept, so unmerged ones drop out.
    With `since` and/or `until`, only pull requests opened in that period that clearly match the
    topic (see SEARCH_PRS_IN_PERIOD). `repos` limits the search to the selected repositories.
    """
    if not topic or not topic.strip() or limit < 1:
        return []
    repo, folder = _split_component(component, repo)
    rows = _search("pull requests", topic, repo, limit, (SEARCH_PRS, SEARCH_PRS_IN_PERIOD),
                   repos=repos, since=since, until=until, driver=driver, embedder=embedder)
    hits = _in_folder([hit for hit in map(to_pr_hit, rows) if hit is not None], folder)
    return hits[:limit]
    return hits[:limit]
