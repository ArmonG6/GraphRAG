"""A small, consistent fake repository used until ingestion fills Neo4j.

All retrieval stubs read from here, so an ID returned by one function always
exists in the others. Every object is a real model from `retrieval.models`, so
if the contract changes and this data no longer fits, importing it fails.

Built-in scenarios (tests rely on them):
  - `storage` has exactly one contributor (Samantha): the bus-factor example.
  - Sam never commits to `cache` but reviews its PR: reviews add expertise.
  - "sam" matches two people (Sam Lee, Samantha Ortiz): ambiguous name lookup.
  - dependabot is a bot: has activity, but no expertise score.
  - PR #18 was squash-merged: no linked commits.
"""

import hashlib
from datetime import datetime, timezone

from retrieval.models import (
    CommitRef,
    ContributorRef,
    ContributorRow,
    ExpertRow,
    PullRequestRef,
    ReviewerRef,
)

REPO = "acme/shop"


def _component_key(name: str) -> str:
    return f"{REPO}:{name}"


def _day(month: int, day: int) -> datetime:
    return datetime(2026, month, day, 12, 0, tzinfo=timezone.utc)


def _sha(label: str) -> str:
    """Deterministic, realistic-looking 40-char SHA."""
    return hashlib.sha1(label.encode()).hexdigest()


# --- Nodes ----------------------------------------------------------------------

COMPONENTS: dict[str, str] = {  # component_key -> name
    _component_key(name): name for name in ("api", "cache", "storage")
}

ADA = ContributorRef(contributor_id="c-ada", display_name="Ada Park", github_login="adapark")
SAM = ContributorRef(contributor_id="c-sam", display_name="Sam Lee", github_login="samlee")
SAMANTHA = ContributorRef(contributor_id="c-samantha", display_name="Samantha Ortiz", github_login="sortiz")
BOT = ContributorRef(contributor_id="c-dependabot", display_name="dependabot[bot]", github_login="dependabot", is_bot=True)

CONTRIBUTORS: dict[str, ContributorRef] = {c.contributor_id: c for c in (ADA, SAM, SAMANTHA, BOT)}


def _commit(label, author, when, message, summary, paths, additions, deletions) -> CommitRef:
    """Build a commit whose file and component keys are derived from its paths."""
    return CommitRef(
        sha=_sha(label),
        repo=REPO,
        message=message,
        summary=summary,
        committed_at=when,
        author=author,
        additions=additions,
        deletions=deletions,
        file_keys=[f"{REPO}:{p}" for p in paths],
        component_keys=sorted({_component_key(p.split("/")[0]) for p in paths}),
    )


COMMITS: list[CommitRef] = [
    _commit("ada-lru", ADA, _day(8, 3), "Add LRU cache for product lookups",
            "Introduces an in-memory LRU cache in front of the product database to cut repeated lookups.",
            ["cache/lru.py", "cache/__init__.py"], 180, 4),
    _commit("ada-ttl", ADA, _day(8, 10), "Add TTL expiry to cache entries",
            "Cache entries now expire after a configurable time-to-live so stale prices are not served.",
            ["cache/lru.py", "cache/ttl.py"], 95, 12),
    _commit("ada-invalidate", ADA, _day(9, 2), "Invalidate product cache on price update",
            "When a product price changes through the API, the matching cache entry is evicted immediately.",
            ["cache/invalidation.py", "api/products.py"], 60, 8),
    _commit("sam-pagination", SAM, _day(8, 5), "Add /products pagination",
            "Adds cursor-based pagination to the products endpoint.",
            ["api/products.py", "api/pagination.py"], 140, 20),
    _commit("sam-backoff", SAM, _day(8, 21), "Retry upstream calls with exponential backoff",
            "Upstream HTTP calls are retried with exponential backoff and jitter instead of failing on the first error.",
            ["api/client.py"], 75, 15),
    _commit("samantha-s3", SAMANTHA, _day(7, 14), "Add S3 storage backend",
            "Adds an S3-backed storage backend for product images.",
            ["storage/s3.py", "storage/__init__.py"], 210, 0),
    _commit("samantha-chunked", SAMANTHA, _day(9, 12), "Stream large uploads in chunks",
            "Large image uploads are streamed to S3 in multipart chunks instead of being loaded into memory.",
            ["storage/s3.py", "storage/upload.py"], 130, 40),
    _commit("bot-requests", BOT, _day(9, 20), "Bump requests from 2.31.0 to 2.32.3",
            "Dependency update: bumps the requests library.",
            ["api/requirements.txt"], 1, 1),
]

COMMITS_BY_SHA: dict[str, CommitRef] = {c.sha: c for c in COMMITS}


def _shas(*labels: str) -> list[str]:
    return [_sha(label) for label in labels]


def _review(who: ContributorRef, state: str, when: datetime) -> ReviewerRef:
    return ReviewerRef(**who.model_dump(), state=state, submitted_at=when)


PULL_REQUESTS: list[PullRequestRef] = [
    PullRequestRef(
        pr_key=f"{REPO}#12", repo=REPO, number=12, title="LRU cache with TTL for product lookups",
        summary="Adds a product lookup cache with LRU eviction and time-based expiry.",
        created_at=_day(8, 3), merged_at=_day(8, 12), author=ADA,
        reviewers=[
            _review(SAM, "CHANGES_REQUESTED", _day(8, 6)),  # Sam reviews cache code without ever committing to it
            _review(SAM, "APPROVED", _day(8, 11)),
        ],
        commit_shas=_shas("ada-lru", "ada-ttl"),
        component_keys=[_component_key("cache")],
    ),
    PullRequestRef(
        pr_key=f"{REPO}#15", repo=REPO, number=15, title="Exponential backoff for upstream retries",
        summary="Makes upstream API calls resilient by retrying with exponential backoff and jitter.",
        created_at=_day(8, 20), merged_at=_day(8, 22), author=SAM,
        reviewers=[_review(ADA, "APPROVED", _day(8, 22))],
        commit_shas=_shas("sam-backoff"),
        component_keys=[_component_key("api")],
    ),
    PullRequestRef(
        pr_key=f"{REPO}#18", repo=REPO, number=18, title="Chunked multipart uploads to S3",
        summary="Streams large uploads to S3 in chunks to keep memory use flat.",
        created_at=_day(9, 10), merged_at=_day(9, 12), author=SAMANTHA,
        reviewers=[],
        commit_shas=[],  # squash-merged: the PR -> commit link is lost
        component_keys=[_component_key("storage")],
    ),
]

PULL_REQUESTS_BY_KEY: dict[str, PullRequestRef] = {pr.pr_key: pr for pr in PULL_REQUESTS}


# --- Derived activity (what the graph loader + expertise scorer would compute) ----

def _activity_rows() -> list[ContributorRow]:
    """Per (contributor, component) commit and review totals.

    Simplification: a commit's full additions+deletions count toward every
    component it touches. The real query sums MODIFIES.added/deleted per file.
    """
    rows: dict[tuple[str, str], dict] = {}

    def row(contributor: ContributorRef, component_key: str) -> dict:
        key = (contributor.contributor_id, component_key)
        return rows.setdefault(key, dict(contributor=contributor, component_key=component_key,
                                         commit_count=0, lines_changed=0, review_count=0, last_active=None))

    def touch(r: dict, when: datetime | None) -> None:
        if when and (r["last_active"] is None or when > r["last_active"]):
            r["last_active"] = when

    for c in COMMITS:
        for component_key in c.component_keys:
            r = row(c.author, component_key)
            r["commit_count"] += 1
            r["lines_changed"] += c.additions + c.deletions
            touch(r, c.committed_at)

    for pr in PULL_REQUESTS:
        for review in pr.reviewers:
            reviewer = CONTRIBUTORS[review.contributor_id]
            for component_key in pr.component_keys:
                r = row(reviewer, component_key)
                r["review_count"] += 1
                touch(r, review.submitted_at)

    return [ContributorRow(**r) for r in rows.values()]


CONTRIBUTOR_ROWS: list[ContributorRow] = _activity_rows()

# Hand-picked EXPERT_IN scores (0-1). Bots get none. Sam's cache score comes from reviews only.
EXPERT_SCORES: dict[tuple[str, str], float] = {
    ("c-ada", _component_key("cache")): 0.92,
    ("c-ada", _component_key("api")): 0.25,
    ("c-sam", _component_key("api")): 0.81,
    ("c-sam", _component_key("cache")): 0.30,
    ("c-samantha", _component_key("storage")): 0.95,
}

EXPERT_ROWS: list[ExpertRow] = [
    ExpertRow(**row.model_dump(), score=EXPERT_SCORES[(row.contributor.contributor_id, row.component_key)])
    for row in CONTRIBUTOR_ROWS
    if (row.contributor.contributor_id, row.component_key) in EXPERT_SCORES
]
