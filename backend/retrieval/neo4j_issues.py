"""Searching the Jira issues in the Neo4j graph.

Issues are found by words, not by meaning: the graph holds a full-text index over each
issue's summary and description (created by ingestion/sync_jira_graph.py), and this module
asks it for the issues that match the question's topic. That needs no embeddings, so it
works as soon as the graph projection has run.

Two things it cannot do, on purpose:
  - it does not search across Jira sites the selection left out, and
  - it does not invent issues: no index means no results, which the caller reports as
    "nothing in Jira matched" rather than an error.

Graph shape it reads (see the header of ingestion/jira_schema.sql):
  (:JiraIssue)-[:IN]->(:JiraProject)
  (:JiraIssue)<-[:ASSIGNED_TO]-(:JiraUser)      (:JiraUser)<-[:REPORTED]-(:JiraIssue)
  (:JiraUser)-[:SAME_PERSON_AS]->(:User)        matched on commit email
"""

import logging
import re
from datetime import date, datetime

from neo4j import READ_ACCESS, Driver

from retrieval.backend import get_graph_driver
from retrieval.models import IssueHit, JiraPerson
from retrieval.neo4j_search import to_datetime
from retrieval.period import start_of

log = logging.getLogger(__name__)

# Created by ingestion/sync_jira_graph.py. Named here so a missing index is recognisable.
ISSUE_INDEX = "jira_issue_text"

# The issue, its project, and the people on it, with the GitHub account a Jira person was
# matched to by email (absent when their email is hidden or no commit uses it).
SEARCH_ISSUES = """
CALL db.index.fulltext.queryNodes($index, $text) YIELD node AS i, score
MATCH (i:JiraIssue)-[:IN]->(p:JiraProject)
WHERE ($projects IS NULL OR (p.site + '/' + p.key) IN $projects)
  AND ($since IS NULL OR coalesce(i.updated_at, i.created_at) >= $since)
  AND ($until IS NULL OR coalesce(i.updated_at, i.created_at) < $until)
OPTIONAL MATCH (i)<-[:ASSIGNED_TO]-(a:JiraUser)
OPTIONAL MATCH (a)-[:SAME_PERSON_AS]->(au:User)
WITH i, p, score, a, head(collect(DISTINCT au.login)) AS assignee_login
OPTIONAL MATCH (i)<-[:REPORTED]-(r:JiraUser)
OPTIONAL MATCH (r)-[:SAME_PERSON_AS]->(ru:User)
WITH i, p, score, a, assignee_login, r, head(collect(DISTINCT ru.login)) AS reporter_login
RETURN i.key AS key, i.site AS site, p.key AS project_key, i.summary AS summary,
       i.description AS description, i.status AS status, i.issue_type AS issue_type,
       i.priority AS priority, i.labels AS labels, i.created_at AS created_at,
       i.updated_at AS updated_at, i.resolved_at AS resolved_at, i.url AS url,
       i.pg_id AS uid, score,
       a.account_id AS assignee_id, a.display_name AS assignee_name, assignee_login AS assignee_login,
       r.account_id AS reporter_id, r.display_name AS reporter_name, reporter_login AS reporter_login
ORDER BY score DESC, key
LIMIT $limit
"""

# The issues one person is on: what they are assigned, what they filed. Reached through the
# email match, because Jira and GitHub are otherwise separate graphs. Open issues first.
PERSON_ISSUES = """
MATCH (c:Contributor)-[:SAME_PERSON_AS]-(j:JiraUser)
WHERE toLower(coalesce(c.name, '')) CONTAINS $q
   OR toLower(coalesce(c.login, '')) = $q
   OR toLower(c.contributor_id) = $q
MATCH (i:JiraIssue)<-[rel:ASSIGNED_TO|REPORTED|CREATED]-(j)
MATCH (i)-[:IN]->(p:JiraProject)
WHERE ($projects IS NULL OR (p.site + '/' + p.key) IN $projects)
OPTIONAL MATCH (i)<-[:ASSIGNED_TO]-(a:JiraUser)
OPTIONAL MATCH (a)-[:SAME_PERSON_AS]->(au:User)
WITH i, p, j, rel, a, head(collect(DISTINCT au.login)) AS assignee_login
OPTIONAL MATCH (i)<-[:REPORTED]-(r:JiraUser)
OPTIONAL MATCH (r)-[:SAME_PERSON_AS]->(ru:User)
WITH i, p, j, rel, a, assignee_login, r, head(collect(DISTINCT ru.login)) AS reporter_login
RETURN i.key AS key, i.site AS site, p.key AS project_key, i.summary AS summary,
       i.description AS description, i.status AS status, i.issue_type AS issue_type,
       i.priority AS priority, i.labels AS labels, i.created_at AS created_at,
       i.updated_at AS updated_at, i.resolved_at AS resolved_at, i.url AS url,
       i.pg_id AS uid, 1.0 AS score, type(rel) AS relation,
       a.account_id AS assignee_id, a.display_name AS assignee_name, assignee_login AS assignee_login,
       r.account_id AS reporter_id, r.display_name AS reporter_name, reporter_login AS reporter_login
ORDER BY i.resolved_at IS NOT NULL, coalesce(i.updated_at, i.created_at) DESC, i.key
LIMIT $limit
"""

# Words that describe the question rather than the issue ("what did we do about ...").
STOPWORDS = {
    "the", "and", "for", "with", "who", "what", "which", "how", "does", "did", "was", "were",
    "are", "is", "about", "from", "into", "our", "we", "us", "any", "there", "this", "that",
    "these", "those", "issue", "issues", "ticket", "tickets", "jira", "worked", "work",
}

_LUCENE_SPECIAL = re.compile(r'([+\-!(){}\[\]^"~*?:\\/])')

# An issue key as people write it ("SCRUM-52"). The key is a property, not part of the
# indexed text, so a question that names one is looked up directly rather than searched.
ISSUE_KEY = re.compile(r"\b([A-Za-z][A-Za-z0-9_]{1,9})-(\d+)\b")

# "sprint 2", "sprint #2": a sprint is a relationship, never text in the issue, so asking
# what is in one has to go through IN_SPRINT instead of the word index.
# "sprint two" is how people say "sprint 2", so number words count as numbers.
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
SPRINT_MENTION = re.compile(
    r"\bsprint\s*#?\s*-?\s*(\d+|" + "|".join(_NUMBER_WORDS) + r")\b",
    re.IGNORECASE,
)

# "What is sprint 2 looking like" is about the whole sprint, so list more than a search would.
SPRINT_ISSUES_SHOWN = 25


def issue_keys(text: str) -> list[str]:
    """The issue keys a question names, in the order they appear, without repeats."""
    found = [f"{project.upper()}-{number}" for project, number in ISSUE_KEY.findall(text or "")]
    return list(dict.fromkeys(found))


def lucene_query(topic: str) -> str:
    """
    A Lucene query ORing the topic's words, so "payment retries" matches an issue that says
    either word. Special characters are escaped: a question is not a query language.
    """
    words = [w for w in re.findall(r"[a-z0-9]+", (topic or "").lower()) if len(w) >= 3]
    kept = [w for w in words if w not in STOPWORDS] or words
    if not kept:
        return ""
    return " OR ".join(_LUCENE_SPECIAL.sub(r"\\\1", word) for word in dict.fromkeys(kept))


# A question that names an issue key gets that issue, whatever its words are.
ISSUES_BY_KEY = """
MATCH (i:JiraIssue)-[:IN]->(p:JiraProject)
WHERE toUpper(i.key) IN $keys
  AND ($projects IS NULL OR (p.site + '/' + p.key) IN $projects)
OPTIONAL MATCH (i)<-[:ASSIGNED_TO]-(a:JiraUser)
OPTIONAL MATCH (a)-[:SAME_PERSON_AS]->(au:User)
WITH i, p, a, head(collect(DISTINCT au.login)) AS assignee_login
OPTIONAL MATCH (i)<-[:REPORTED]-(r:JiraUser)
OPTIONAL MATCH (r)-[:SAME_PERSON_AS]->(ru:User)
WITH i, p, a, assignee_login, r, head(collect(DISTINCT ru.login)) AS reporter_login
RETURN i.key AS key, i.site AS site, p.key AS project_key, i.summary AS summary,
       i.description AS description, i.status AS status, i.issue_type AS issue_type,
       i.priority AS priority, i.labels AS labels, i.created_at AS created_at,
       i.updated_at AS updated_at, i.resolved_at AS resolved_at, i.url AS url,
       i.pg_id AS uid, 2.0 AS score,
       a.account_id AS assignee_id, a.display_name AS assignee_name, assignee_login AS assignee_login,
       r.account_id AS reporter_id, r.display_name AS reporter_name, reporter_login AS reporter_login
LIMIT $limit
"""


# The issues of the sprint the question names, most useful first: open work before done.
SPRINT_ISSUES = """
MATCH (s:JiraSprint)-[:ON]->(b:JiraBoard)-[:FOR]->(p:JiraProject)
WHERE ($projects IS NULL OR (p.site + '/' + p.key) IN $projects)
  AND toLower(s.name) CONTAINS $sprint
MATCH (i:JiraIssue)-[:IN_SPRINT]->(s)
OPTIONAL MATCH (i)<-[:ASSIGNED_TO]-(a:JiraUser)
OPTIONAL MATCH (a)-[:SAME_PERSON_AS]->(au:User)
WITH i, p, s, a, head(collect(DISTINCT au.login)) AS assignee_login
OPTIONAL MATCH (i)<-[:REPORTED]-(r:JiraUser)
OPTIONAL MATCH (r)-[:SAME_PERSON_AS]->(ru:User)
WITH i, p, s, a, assignee_login, r, head(collect(DISTINCT ru.login)) AS reporter_login
RETURN i.key AS key, i.site AS site, p.key AS project_key, i.summary AS summary,
       i.description AS description, i.status AS status, i.issue_type AS issue_type,
       i.priority AS priority, i.labels AS labels, i.created_at AS created_at,
       i.updated_at AS updated_at, i.resolved_at AS resolved_at, i.url AS url,
       i.pg_id AS uid, 1.5 AS score, s.name AS sprint,
       a.account_id AS assignee_id, a.display_name AS assignee_name, assignee_login AS assignee_login,
       r.account_id AS reporter_id, r.display_name AS reporter_name, reporter_login AS reporter_login
ORDER BY i.resolved_at IS NOT NULL, coalesce(i.updated_at, i.created_at) DESC, i.key
LIMIT $limit
"""


def sprint_name(text: str) -> str | None:
    """
    "what's sprint two looking like" -> "sprint 2", to match against the sprint's name.

    Number words are read as numbers, and the sprint's own name is matched loosely
    ("sprint 2" is contained in "SCRUM Sprint 2"), so the site's naming does not matter.
    """
    match = SPRINT_MENTION.search(text or "")
    if not match:
        return None
    number = match.group(1).lower()
    return f"sprint {_NUMBER_WORDS.get(number, number)}"


def _person(account_id, name, login) -> JiraPerson | None:
    if not account_id:
        return None
    return JiraPerson(account_id=account_id, name=name or account_id, github_login=login or None)


def to_issue_hit(row: dict) -> IssueHit | None:
    """One row of SEARCH_ISSUES as an IssueHit, or None if the row cannot be an issue."""
    created = to_datetime(row.get("created_at"))
    key, site = row.get("key"), row.get("site")
    if not key or not site or created is None:
        log.warning("   skipping a Jira issue row without a key, site or creation time: %s", row.get("key"))
        return None
    return IssueHit(
        issue_key=f"{site}/{key}",
        key=key,
        site=site,
        project_key=row.get("project_key") or key.split("-", 1)[0],
        summary=row.get("summary") or key,
        description=row.get("description") or None,
        status=row.get("status"),
        issue_type=row.get("issue_type"),
        priority=row.get("priority"),
        labels=[label for label in (row.get("labels") or []) if label],
        created_at=created,
        updated_at=to_datetime(row.get("updated_at")),
        resolved_at=to_datetime(row.get("resolved_at")),
        assignee=_person(row.get("assignee_id"), row.get("assignee_name"), row.get("assignee_login")),
        reporter=_person(row.get("reporter_id"), row.get("reporter_name"), row.get("reporter_login")),
        url=row.get("url"),
        score=float(row.get("score") or 0.0),
        relation=(row.get("relation") or "").lower() or None,
        sprint=row.get("sprint") or None,
    )


def issues_for_person(
    name: str,
    *,
    projects: list[str] | None = None,
    limit: int = 10,
    driver: Driver | None = None,
) -> list[IssueHit]:
    """
    The issues a person is assigned or filed, open ones first.

    The person is matched on their GitHub side (name, login or contributor id) and reached
    through SAME_PERSON_AS, so this only finds people whose Jira email matches a commit
    email. Without the projection, or for someone with no Jira account, the result is empty.
    """
    query = (name or "").strip().lstrip("@").lower()
    if not query or limit < 1:
        return []
    params = {"q": query, "projects": projects or None, "limit": max(1, limit)}
    driver = driver or get_graph_driver()
    try:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            rows = session.execute_read(lambda tx: [record.data() for record in tx.run(PERSON_ISSUES, **params)])
    except Exception as error:  # noqa: BLE001 - a graph without the Jira projection has no such people
        if _no_jira(error):
            return []
        raise
    hits = [hit for hit in map(to_issue_hit, rows) if hit is not None]
    log.info("   Neo4j Jira issues for %r: %d rows", name, len(hits))
    return hits[:limit]


def _no_jira(error) -> bool:
    """True for "this graph has not been built with Jira in it" errors, which are not failures."""
    message = str(error).lower()
    return "index" in message and any(hint in message for hint in
                                      ("not found", "no such index", "fulltext", "no procedure"))


def search_issues(
    topic: str,
    *,
    projects: list[str] | None = None,
    limit: int = 10,
    since: date | None = None,
    until: date | None = None,
    driver: Driver | None = None,
) -> list[IssueHit]:
    """Issues whose summary or description matches the topic's words, best first.

    `projects` limits the search to those "<site>/<KEY>" Jira projects (the app's selection).
    Without the full-text index (no Jira has been projected into the graph yet) there is
    nothing to find, so the result is empty rather than an error.
    """
    # Ask what the question names *before* reaching for the graph: a topic with no usable
    # words and no issue key has nothing to look up, so it must not need a database.
    keys = issue_keys(topic)
    query = lucene_query(topic)
    if limit < 1 or (not keys and not query):
        return []

    driver = driver or get_graph_driver()
    found: list[IssueHit] = []

    # An issue the question names by key comes first, exactly as it is.
    if keys:
        try:
            with driver.session(default_access_mode=READ_ACCESS) as session:
                rows = session.execute_read(
                    lambda tx: [record.data() for record in tx.run(
                        ISSUES_BY_KEY, keys=keys, projects=projects or None, limit=max(1, limit))])
        except Exception as error:  # noqa: BLE001 - a graph without the Jira projection is not a failure
            if _no_jira(error):
                return []
            raise
        found = [hit for hit in map(to_issue_hit, rows) if hit is not None]
        log.info("   Jira issues named by key: %s", [hit.key for hit in found])

    # "What is sprint 2 looking like?" names a sprint, not a subject: its issues are the answer.
    sprint = sprint_name(topic)
    if sprint:
        limit = max(limit, SPRINT_ISSUES_SHOWN)
        try:
            with driver.session(default_access_mode=READ_ACCESS) as session:
                rows = session.execute_read(
                    lambda tx: [record.data() for record in tx.run(
                        SPRINT_ISSUES, sprint=sprint, projects=projects or None, limit=max(1, limit))])
        except Exception as error:  # noqa: BLE001 - a graph without the Jira projection is not a failure
            if _no_jira(error):
                return found[:limit]
            raise
        in_sprint = [hit for hit in map(to_issue_hit, rows) if hit is not None]
        if in_sprint:
            log.info("   Jira issues in %s: %d", sprint, len(in_sprint))
            seen = {hit.issue_key for hit in found}
            found += [hit for hit in in_sprint if hit.issue_key not in seen]

    if len(found) >= limit:
        return found[:limit]
    params = {
        "index": ISSUE_INDEX, "text": query, "projects": projects or None, "limit": max(1, limit),
        "since": start_of(since), "until": start_of(until),
    }
    try:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            rows = session.execute_read(lambda tx: [record.data() for record in tx.run(SEARCH_ISSUES, **params)])
    except Exception as error:  # noqa: BLE001 - a graph without the Jira projection is not a failure
        if _no_jira(error):
            log.info("   no Jira issue index in the graph yet; run ingestion/sync_jira_graph.py")
            return found[:limit]
        raise
    hits = [hit for hit in map(to_issue_hit, rows) if hit is not None]
    seen = {hit.issue_key for hit in found}
    hits = found + [hit for hit in hits if hit.issue_key not in seen]
    log.info("   Neo4j Jira issue search: %d rows, kept %d", len(rows), min(len(hits), limit))
    return hits[:limit]
