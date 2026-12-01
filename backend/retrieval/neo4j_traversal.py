"""The structural lookups on the team's Neo4j graph (used when RETRIEVAL_BACKEND=neo4j).

Reads what ingestion/expertise.py writes:
  (:Component {component_key, name, repo, is_test})
  (:Contributor)-[:EXPERT_IN {score, commit_count, lines_changed, review_count, last_active}]->(:Component)
  (:Contributor)-[:CONTRIBUTED_TO {score, commit_count, lines_changed, review_count, last_active}]->(:Component)
  Contributor {commit_count, pr_count, review_count, first_active, last_active}: each person's totals
Contributor nodes are User nodes (people with a GitHub account: name, login) and Author nodes
(git authors without one: name), both with the contributor_id the search uses. Profiles also
follow (:Contributor)-[:AUTHORED]->(:Commit). Every query is read-only and takes its values
as parameters.

The stored counts cover all history. With a time limit, the lookups count from the commits and
reviews themselves instead (ACTIVITY_IN_PERIOD), the same way ingestion/expertise.py does: with
no dates, that query gives exactly the stored counts.
"""

import logging
from datetime import date
from typing import Any

from neo4j import READ_ACCESS, Driver

from retrieval.backend import get_graph_driver
from retrieval.components import changes_with_everything, match_component
from retrieval.models import ContributorProfile, ContributorRef, ContributorRow, ExpertRow
from retrieval.neo4j_search import to_commit_ref, to_datetime
from retrieval import scope
from retrieval.people import match_rank
from retrieval.period import start_of

TOP_COMPONENTS_IN_PROFILE = 5
RECENT_COMMITS_IN_PROFILE = 5
OTHER_MATCHES_LISTED = 5

log = logging.getLogger(__name__)

# A full key, as the pipeline passes it on once a name is matched: one lookup on an indexed key.
COMPONENT_BY_KEY = "MATCH (c:Component {component_key: $key}) RETURN c.component_key AS key"

COMPONENTS = """
MATCH (c:Component)
WHERE ($repo IS NULL OR c.repo = $repo) AND ($repos IS NULL OR c.repo IN $repos)
RETURN c.component_key AS key, c.name AS name
ORDER BY key
"""

_PERSON = """p.contributor_id AS contributor_id, coalesce(p.name, p.login) AS name, p.login AS login,
       coalesce(p.is_bot, false) AS is_bot"""

_ACTIVITY = """e.commit_count AS commit_count, e.lines_changed AS lines_changed,
       e.review_count AS review_count, e.last_active AS last_active"""

EXPERTS = f"""
MATCH (p:Contributor)-[e:EXPERT_IN]->(:Component {{component_key: $key}})
WHERE NOT coalesce(p.is_bot, false)
RETURN {_PERSON}, e.score AS score, {_ACTIVITY}
ORDER BY score DESC, contributor_id
LIMIT $limit
"""

CONTRIBUTORS = f"""
MATCH (p:Contributor)-[e:CONTRIBUTED_TO]->(:Component {{component_key: $key}})
RETURN {_PERSON}, {_ACTIVITY}
ORDER BY commit_count + review_count DESC, lines_changed DESC, contributor_id
"""


# People whose name, login or git author name contains the query; match_rank() then orders them.
PEOPLE_NAMED = f"""
MATCH (p:Contributor)
OPTIONAL MATCH (p)-[:AUTHORED]->(c:Commit)
WITH p, [name IN collect(DISTINCT c.author_name) WHERE name IS NOT NULL] AS aliases, count(c) AS authored
WHERE toLower(coalesce(p.name, '')) CONTAINS $q OR toLower(coalesce(p.login, '')) CONTAINS $q
   OR toLower(p.contributor_id) = $q OR any(alias IN aliases WHERE toLower(alias) CONTAINS $q)
RETURN {_PERSON}, aliases, coalesce(p.commit_count, authored) AS commit_count,
       coalesce(p.pr_count, 0) AS pr_count, coalesce(p.review_count, 0) AS review_count,
       p.first_active AS first_active, p.last_active AS last_active
"""

PERSON_COMPONENTS = f"""
MATCH (p:Contributor {{contributor_id: $id}})-[e:CONTRIBUTED_TO]->(c:Component)
RETURN c.component_key AS key, {_PERSON}, coalesce(e.score, 0.0) AS score, {_ACTIVITY},
       EXISTS {{ (p)-[:EXPERT_IN]->(c) }} AS is_expert
ORDER BY key
"""

# The same columns as the topic search returns, so to_commit_ref() reads them; merge commits skipped.
RECENT_COMMITS = """
MATCH (:Contributor {contributor_id: $id})-[:AUTHORED]->(c:Commit)-[:IN]->(r:Repository)
WHERE COUNT { (c)-[:PARENT]->() } <= 1
  AND ($since IS NULL OR c.committed_at >= $since) AND ($until IS NULL OR c.committed_at < $until)
WITH c, r ORDER BY c.committed_at DESC LIMIT $limit
OPTIONAL MATCH (u:User)-[:AUTHORED]->(c)
OPTIONAL MATCH (c)-[:MODIFIES]->(f:File)
WITH c, r, u, collect(f.path) AS paths
RETURN c.sha AS sha, r.full_name AS repo, c.message AS message, c.llm_summary AS summary,
       c.committed_at AS committed_at, c.additions AS additions, c.deletions AS deletions,
       c.author_name AS author_name, c.author_email AS author_email,
       u.pg_id AS user_id, u.login AS login, u.name AS user_name, u.type AS user_type, paths
ORDER BY committed_at DESC
"""

# Activity inside a period, per person and component, counted the way ingestion/expertise.py counts
# it: commits (not merges) that changed the component's files, with the lines they changed there;
# and pull requests by someone else they reviewed that changed it (through the pull request's merge
# commit), once per pull request, dated by their latest review. $key limits it to one component and
# $id to one person; with no dates it gives the stored all-history counts exactly.
ACTIVITY_IN_PERIOD = f"""
CALL () {{
  MATCH (p:Contributor)-[:AUTHORED]->(c:Commit)-[m:MODIFIES]->(:File)-[:BELONGS_TO]->(comp:Component)
  WHERE ($key IS NULL OR comp.component_key = $key) AND ($id IS NULL OR p.contributor_id = $id)
    AND count {{ (c)-[:PARENT]->() }} <= 1
    AND ($since IS NULL OR c.committed_at >= $since) AND ($until IS NULL OR c.committed_at < $until)
  RETURN p, comp, count(DISTINCT c) AS commits, sum(coalesce(m.additions, 0) + coalesce(m.deletions, 0)) AS lines,
         0 AS reviews, max(c.committed_at) AS last
  UNION ALL
  MATCH (p:Contributor)-[r:REVIEWED]->(pr:PullRequest)-[:MERGED_AS]->(:Commit)-[:MODIFIES]->(:File)-[:BELONGS_TO]->(comp:Component)
  WHERE ($key IS NULL OR comp.component_key = $key) AND ($id IS NULL OR p.contributor_id = $id)
    AND NOT (p)-[:OPENED]->(pr)
  WITH p, comp, pr, max(coalesce(r.submitted_at, pr.created_at)) AS at
  WHERE ($since IS NULL OR at >= $since) AND ($until IS NULL OR at < $until)
  RETURN p, comp, 0 AS commits, 0 AS lines, count(pr) AS reviews, max(at) AS last
}}
WITH p, comp, sum(commits) AS commit_count, sum(lines) AS lines_changed, sum(reviews) AS review_count,
     max(last) AS last_active
RETURN comp.component_key AS key, {_PERSON}, commit_count, lines_changed, review_count, last_active
ORDER BY commit_count + review_count DESC, lines_changed DESC, key, contributor_id
"""

# One person's totals inside a period, as the stored ones are counted (see PERSON_* in
# ingestion/expertise.py): commits that aren't merges, pull requests opened, and pull requests by
# someone else they reviewed, once each, dated by their latest review.
PERSON_TOTALS_IN_PERIOD = """
MATCH (p:Contributor {contributor_id: $id})
OPTIONAL MATCH (p)-[:AUTHORED]->(c:Commit)
  WHERE count { (c)-[:PARENT]->() } <= 1
    AND ($since IS NULL OR c.committed_at >= $since) AND ($until IS NULL OR c.committed_at < $until)
WITH p, count(DISTINCT c) AS commit_count
OPTIONAL MATCH (p)-[:OPENED]->(o:PullRequest)
  WHERE ($since IS NULL OR o.created_at >= $since) AND ($until IS NULL OR o.created_at < $until)
WITH p, commit_count, count(DISTINCT o) AS pr_count
OPTIONAL MATCH (p)-[r:REVIEWED]->(pr:PullRequest) WHERE NOT (p)-[:OPENED]->(pr)
WITH commit_count, pr_count, pr, max(coalesce(r.submitted_at, pr.created_at)) AS at
RETURN commit_count, pr_count,
       count(CASE WHEN pr IS NOT NULL AND ($since IS NULL OR at >= $since) AND ($until IS NULL OR at < $until)
             THEN pr END) AS review_count
"""


def _read(driver: Driver | None, query: str, **params: Any) -> list[dict[str, Any]]:
    driver = driver or get_graph_driver()
    with driver.session(default_access_mode=READ_ACCESS) as session:
        return session.execute_read(lambda tx: [record.data() for record in tx.run(query, **params)])


def _person(row: dict[str, Any]) -> ContributorRef:
    return ContributorRef(
        contributor_id=row["contributor_id"],
        display_name=row.get("name") or row.get("login") or row["contributor_id"],
        github_login=row.get("login"),
        is_bot=bool(row.get("is_bot")),
    )


def _activity(row: dict[str, Any], key: str) -> dict[str, Any]:
    return {
        "contributor": _person(row),
        "component_key": key,
        "commit_count": int(row.get("commit_count") or 0),
        "lines_changed": int(row.get("lines_changed") or 0),
        "review_count": int(row.get("review_count") or 0),
        "last_active": to_datetime(row.get("last_active")),
    }


def resolve_component_key(component: str, repo: str | None = None, *, repos: list[str] | None = None,
                          driver: Driver | None = None) -> str | None:
    """The component_key a name refers to ("issue tracker" -> "owner/repo:issuetracker"), or None.

    Takes a name as people say it (see retrieval.components.match_component) or a full key. An
    exact key or name is taken as it is, so "owner/repo:root" never turns into "(root)".
    `repos` limits the names to those repositories.
    """
    component = (component or "").strip()
    if not component:
        return None
    selected = scope.allowed(repo, repos)
    if ":" in component:
        if _read(driver, COMPONENT_BY_KEY, key=component):
            prefix = component.split(":", 1)[0]
            if selected is None or prefix in selected:
                return component
            log.info("   %s is not one of the selected repositories", prefix)
            return None
        prefix, component = component.split(":", 1)
        repo = repo or prefix.strip() or None
        selected = scope.allowed(repo, repos)
    rows = _read(driver, COMPONENTS, repo=repo, repos=list(selected) if selected else None)
    name = match_component(component, [row["name"] for row in rows])
    if name is None:
        log.info('   no component matches "%s"', component)
        return None
    if name != component:
        log.info('   "%s" is the %s component', component, name)
    return next(row["key"] for row in rows if row["name"] == name)


def get_experts_for_component(component: str, limit: int = 5, *, driver: Driver | None = None) -> list[ExpertRow]:
    """The component's experts, highest score first; bots never. Empty if the component is unknown."""
    key = resolve_component_key(component, driver=driver)
    if key is None:
        return []
    rows = _read(driver, EXPERTS, key=key, limit=max(1, limit))
    return [ExpertRow(**_activity(row, key), score=float(row.get("score") or 0.0)) for row in rows]


def get_component_contributors(component: str, *, since: date | None = None, until: date | None = None,
                               driver: Driver | None = None) -> list[ContributorRow]:
    """Everyone with commits or reviews in the component, most active first; bots flagged.

    With `since` and/or `until`, only activity in that period is counted, and only people with
    some are listed.
    """
    key = resolve_component_key(component, driver=driver)
    if key is None:
        return []
    if since is None and until is None:
        return [ContributorRow(**_activity(row, key)) for row in _read(driver, CONTRIBUTORS, key=key)]
    rows = _read(driver, ACTIVITY_IN_PERIOD, key=key, id=None, since=start_of(since), until=start_of(until))
    return [ContributorRow(**_activity(row, key)) for row in rows]


def split_components(rows: list[dict[str, Any]]) -> tuple[list[ExpertRow], list[ContributorRow]]:
    """A person's components (PERSON_COMPONENTS rows) as "expert in" and "also worked on".

    Expert components come most commits first: ordering by share alone would put tiny folders,
    where they are the only person, ahead of the components they built. The rest come most
    active first. In both lists the repository root and test folders come last, since they change
    along with almost every feature. Up to TOP_COMPONENTS_IN_PROFILE each.
    """
    experts = [ExpertRow(**_activity(row, row["key"]), score=float(row["score"])) for row in rows if row.get("is_expert")]
    experts.sort(key=lambda r: (changes_with_everything(r.component_key), -r.commit_count, -r.score, r.component_key))
    others = [ContributorRow(**_activity(row, row["key"])) for row in rows if not row.get("is_expert")]
    others.sort(key=lambda r: (changes_with_everything(r.component_key), -(r.commit_count + r.review_count),
                               -r.lines_changed, r.component_key))
    return experts[:TOP_COMPONENTS_IN_PROFILE], others[:TOP_COMPONENTS_IN_PROFILE]


def get_contributor_activity(name: str, *, since: date | None = None, until: date | None = None,
                             driver: Driver | None = None) -> ContributorProfile | None:
    """One person's profile: totals, top components and recent commits. None if nobody matches.

    The name can be their GitHub name, login, or a git author name on their commits. When it
    fits more than one person, the best match is profiled and the rest are in other_matches.

    With `since` and/or `until`, the totals, recent commits and period_components cover only that
    period; their expertise and first and last active dates still cover all history.
    """
    query = (name or "").strip().lstrip("@").lower()
    if not query:
        return None
    candidates = [(rank, row) for row in _read(driver, PEOPLE_NAMED, q=query)
                  if (rank := match_rank(query, [row.get("name"), *row["aliases"]], row.get("login"),
                                         row["contributor_id"])) is not None]
    if not candidates:
        log.info('   no one matches "%s"', name)
        return None
    # Best match first; among equally good ones, the most active person.
    candidates.sort(key=lambda pair: (pair[0], -(pair[1]["commit_count"] + pair[1]["pr_count"] + pair[1]["review_count"]),
                                      pair[1]["contributor_id"]))
    best = candidates[0][1]
    others = [_person(row) for _, row in candidates[1:OTHER_MATCHES_LISTED + 1]]
    person = _person(best)
    log.info('   "%s" is %s%s', name, person.display_name, f" ({person.github_login})" if person.github_login else "")
    if others:
        log.info("   also matched: %s", ", ".join(o.display_name for o in others))

    dates = {"since": start_of(since), "until": start_of(until)}
    components = _read(driver, PERSON_COMPONENTS, id=person.contributor_id)
    commits = _read(driver, RECENT_COMMITS, id=person.contributor_id, limit=RECENT_COMMITS_IN_PROFILE, **dates)
    expert_in, worked_on = split_components(components)
    known = {person.display_name.lower(), (person.github_login or "").lower()}
    totals, in_period = best, None
    if since is not None or until is not None:
        [totals] = _read(driver, PERSON_TOTALS_IN_PERIOD, id=person.contributor_id, **dates)
        rows = _read(driver, ACTIVITY_IN_PERIOD, key=None, id=person.contributor_id, **dates)
        in_period = sorted((ContributorRow(**_activity(row, row["key"])) for row in rows),
                           key=lambda r: changes_with_everything(r.component_key))[:TOP_COMPONENTS_IN_PROFILE]
    return ContributorProfile(
        contributor=person,
        first_active=to_datetime(best.get("first_active")),
        last_active=to_datetime(best.get("last_active")),
        commit_count=int(totals["commit_count"]),
        pr_count=int(totals["pr_count"]),
        review_count=int(totals["review_count"]),
        top_components=expert_in,
        other_components=worked_on,
        period_components=in_period,
        other_names=sorted({alias for alias in best["aliases"] if alias.lower() not in known}),
        recent_commits=[ref for ref in map(to_commit_ref, commits) if ref is not None],
        other_matches=others,
    )
