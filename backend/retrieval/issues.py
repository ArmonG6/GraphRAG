"""Jira issue search for topical questions.

The answer pipeline searches the issues a question is about the same way it searches
commits, so "what did we decide about the payment retries?" can cite SCRUM-52 as well as
the commit that fixed it.

Two data sources, chosen by RETRIEVAL_BACKEND (see retrieval/backend.py):
  stub   (default) the fake repository in `retrieval.stub_data`, which has no Jira: no hits
  neo4j  the full-text index over the Jira issues in the graph (retrieval/neo4j_issues.py)
Signatures and return models are the same either way.
"""

from datetime import date

from retrieval import neo4j_issues
from retrieval.backend import use_neo4j
from retrieval.models import IssueHit


def search_issues_by_topic(
    topic: str, projects: list[str] | None = None, limit: int = 10,
    since: date | None = None, until: date | None = None,
) -> list[IssueHit]:
    """Find Jira issues whose summary or description matches a topic.

    Use alongside the commit search for questions about decisions, bugs and planned work:
    the issue usually says what was wanted and what happened, which commits do not. Each
    hit includes its status, assignee and reporter, so follow up on the people it names.

    Args:
        topic: Short description of the subject, e.g. "payment retries".
        projects: Restrict to these Jira projects ("<site>/<KEY>"); the app's selection.
        limit: Maximum hits to return.
        since: Only issues updated on or after this date (YYYY-MM-DD).
        until: Only issues updated before this date (YYYY-MM-DD).

    Returns:
        IssueHits, best match first. Empty when nothing matches, or when no Jira project
        has been ingested into the graph.

    Real version: search the full-text index over issue summaries and descriptions, then
    follow IN to the project and the assignment edges to the people. Words, not meaning:
    issues carry no embeddings yet.
    """
    if not use_neo4j():
        return []  # the fake data has no Jira
    return neo4j_issues.search_issues(topic, projects=projects, limit=limit, since=since, until=until)
