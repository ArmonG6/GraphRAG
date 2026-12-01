"""Topic search: the entry point for topical questions ("who knows the caching logic?").

Vector search finds commits / PRs about a topic; the caller then follows the graph
from those hits to authors, reviewers and components.

Two data sources, chosen by RETRIEVAL_BACKEND (see retrieval/backend.py):
  stub   (default) word overlap against the fake repo in `retrieval.stub_data`
  neo4j  real embeddings and the vector index in the team's graph (retrieval/neo4j_search.py)
Signatures and return models are the same either way.
"""

import re
from datetime import date

from retrieval import neo4j_search, scope as source_scope, stub_data
from retrieval.backend import use_neo4j
from retrieval.models import CommitHit, PullRequestHit
from retrieval.period import within
from retrieval.traversal import resolve_component_key

_STOPWORDS = {"the", "and", "for", "with", "who", "what", "which", "how", "does", "logic", "code", "about", "from", "into"}


def _terms(text: str) -> set[str]:
    """Crude stemming (first 4 letters) so "caching" matches "cache" and "retries" matches "retry"."""
    return {w[:4] for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 3 and w not in _STOPWORDS}


def _similarity(topic_terms: set[str], *texts: str | None) -> float:
    if not topic_terms:
        return 0.0
    doc_terms = set().union(*(_terms(t) for t in texts if t))
    return len(topic_terms & doc_terms) / len(topic_terms)


def _scope(repo: str | None, component: str | None) -> tuple[bool, str | None]:
    """Resolve the optional filters. Returns (valid, component_key)."""
    if component is None:
        return True, None
    key = resolve_component_key(component, repo)
    return key is not None, key


def search_commits_by_topic(
    topic: str, repo: str | None = None, component: str | None = None, limit: int = 10,
    since: date | None = None, until: date | None = None, repos: list[str] | None = None,
) -> list[CommitHit]:
    """Find commits whose changes are about a topic, by meaning rather than exact words.

    Use for topical questions where the subject is a feature, behaviour or
    concept rather than a folder name: "who knows the caching logic?", "who
    worked on retries?", "who touched image uploads?". Each hit includes its
    author, files and components, so you can follow up with
    get_experts_for_component on the components that come back.
    Also search pull requests (search_prs_by_topic) to find reviewers.

    Args:
        topic: Short description of the subject, e.g. "cache invalidation".
        repo: Restrict to one repository ("owner/repo").
        component: Restrict to one component ("cache" or "owner/repo:cache").
        limit: Maximum hits to return.
        since: Only commits from this date on (YYYY-MM-DD), for a time limit in the question.
        repos: Restrict to these repositories; the app's selection. Overrides nothing by itself:
            a single `repo` still narrows further.
        until: Only commits before this date (YYYY-MM-DD); the date itself is not included.

    Returns:
        CommitHits, most similar first. Empty if nothing matches or the
        component is unknown. With a time limit, only commits from that period
        that clearly match the topic.

    Real version: with RETRIEVAL_BACKEND=neo4j, embed `topic`, search the
    commit_embedding vector index, skip merge commits, then follow MODIFIES to the
    files and their top-level folders (components). With a time limit, score every
    commit directly and keep those in the period above a bar set by the topic.
    See retrieval/neo4j_search.py.
    """
    if use_neo4j():
        if component:  # "the issue tracker subsystem" -> its component key, as the expert lookups do
            component = resolve_component_key(component, repo) or component
        return neo4j_search.search_commits(topic, repo=repo, component=component, limit=limit,
                                           repos=repos, since=since, until=until)
    valid, component_key = _scope(repo, component)
    if not valid:
        return []
    topic_terms = _terms(topic)
    selected = source_scope.allowed(repo, repos)
    hits = []
    for c in stub_data.COMMITS:
        if selected and c.repo not in selected:
            continue
        if component_key and component_key not in c.component_keys:
            continue
        if not within(c.committed_at, since, until):
            continue
        score = _similarity(topic_terms, c.message, c.summary)
        if score > 0:
            hits.append(CommitHit(**c.model_dump(), similarity=score))
    hits.sort(key=lambda h: (h.similarity, h.committed_at), reverse=True)
    return hits[: max(1, limit)]


def search_prs_by_topic(
    topic: str, repo: str | None = None, component: str | None = None, limit: int = 10,
    since: date | None = None, until: date | None = None, repos: list[str] | None = None,
) -> list[PullRequestHit]:
    """Find pull requests about a topic, including who reviewed them.

    Use alongside search_commits_by_topic for topical questions. Pull requests
    add what commits cannot: reviewers (with their review state) and a
    higher-level description of the change. A person who reviews many PRs on a
    topic often knows it well even without authoring the commits.

    Args:
        topic: Short description of the subject, e.g. "retry backoff".
        repo: Restrict to one repository ("owner/repo").
        component: Restrict to one component ("cache" or "owner/repo:cache").
        limit: Maximum hits to return.
        since: Only pull requests opened from this date on (YYYY-MM-DD).
        until: Only pull requests opened before this date (YYYY-MM-DD).
        repos: Restrict to these repositories; the app's selection.

    Returns:
        PullRequestHits, most similar first. Empty if nothing matches or the
        component is unknown.

    Real version: with RETRIEVAL_BACKEND=neo4j, embed `topic`, search the
    pull_request_embedding vector index, then follow OPENED to the author, REVIEWED to
    the reviewers (leaving out the author's own replies and bots), and MERGED_AS /
    INCLUDES to the commits and their components. Pull requests that were not merged
    are included. With a time limit, score every pull request directly and keep those
    opened in the period above a bar set by the topic. See retrieval/neo4j_search.py.
    """
    if use_neo4j():
        if component:  # "the issue tracker subsystem" -> its component key, as the expert lookups do
            component = resolve_component_key(component, repo) or component
        return neo4j_search.search_prs(topic, repo=repo, component=component, limit=limit,
                                       repos=repos, since=since, until=until)
    valid, component_key = _scope(repo, component)
    if not valid:
        return []
    topic_terms = _terms(topic)
    selected = source_scope.allowed(repo, repos)
    hits = []
    for pr in stub_data.PULL_REQUESTS:
        if selected and pr.repo not in selected:
            continue
        if component_key and component_key not in pr.component_keys:
            continue
        if not within(pr.created_at, since, until):
            continue
        score = _similarity(topic_terms, pr.title, pr.summary)
        if score > 0:
            hits.append(PullRequestHit(**pr.model_dump(), similarity=score))
    hits.sort(key=lambda h: (h.similarity, h.created_at), reverse=True)
    return hits[: max(1, limit)]
