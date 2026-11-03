"""The structural lookups on the team's Neo4j graph (used when RETRIEVAL_BACKEND=neo4j).

Reads what ingestion/expertise.py writes:
  (:Component {component_key, name, repo, is_test})
  (:Contributor)-[:EXPERT_IN {score, commit_count, lines_changed, review_count, last_active}]->(:Component)
  (:Contributor)-[:CONTRIBUTED_TO {commit_count, lines_changed, review_count, last_active}]->(:Component)
Contributor nodes are User nodes (people with a GitHub account: name, login) and Author nodes
(git authors without one: name), both with the contributor_id the search uses. Every query
is read-only and takes its values as parameters.
"""

import logging
from datetime import datetime, timezone
from typing import Any

from neo4j import READ_ACCESS, Driver

from retrieval.backend import get_graph_driver
from retrieval.components import match_component
from retrieval.models import ContributorRef, ContributorRow, ExpertRow

log = logging.getLogger(__name__)

COMPONENTS = """
MATCH (c:Component) WHERE $repo IS NULL OR c.repo = $repo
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


def _read(driver: Driver | None, query: str, **params: Any) -> list[dict[str, Any]]:
    driver = driver or get_graph_driver()
    with driver.session(default_access_mode=READ_ACCESS) as session:
        return session.execute_read(lambda tx: [record.data() for record in tx.run(query, **params)])


def _to_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if hasattr(value, "to_native"):  # neo4j.time.DateTime
        value = value.to_native()
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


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
        "last_active": _to_datetime(row.get("last_active")),
    }


def resolve_component_key(component: str, repo: str | None = None, *, driver: Driver | None = None) -> str | None:
    """The component_key a name refers to ("issue tracker" -> "owner/repo:issuetracker"), or None.

    Takes a name as people say it (see retrieval.components.match_component) or a full key.
    """
    component = (component or "").strip()
    if not component:
        return None
    if ":" in component:
        prefix, component = component.split(":", 1)
        repo = repo or prefix.strip() or None
    rows = _read(driver, COMPONENTS, repo=repo)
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


def get_component_contributors(component: str, *, driver: Driver | None = None) -> list[ContributorRow]:
    """Everyone with commits or reviews in the component, most active first; bots flagged."""
    key = resolve_component_key(component, driver=driver)
    if key is None:
        return []
    return [ContributorRow(**_activity(row, key)) for row in _read(driver, CONTRIBUTORS, key=key)]
