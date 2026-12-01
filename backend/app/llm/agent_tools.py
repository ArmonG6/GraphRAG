"""LangChain tool wrappers over the retrieval layer.

Each tool returns (content, artifact):
  content  -- compact JSON text the LLM reads
  artifact -- the original Pydantic object(s), for our code (context assembly, citations)

Tool descriptions come from the retrieval docstrings with the "Real version:"
implementation notes removed, so the docstring stays the single source of truth.
Input limits that protect us from an LLM asking for too much live here, not in
the retrieval functions.
"""

import inspect
import json
from datetime import date
from typing import Any, Callable

from langchain_core.tools import BaseTool, StructuredTool

from app.llm.graph_schema import GRAPH_SCHEMA
from retrieval import issues, traversal, vector_search
from retrieval.cypher_runner import DEFAULT_MAX_ROWS
from retrieval.cypher_runner import run_cypher as _run_cypher

MAX_LIMIT = 25


def _description(func: Callable) -> str:
    """The function's docstring minus the trailing "Real version:" notes."""
    return inspect.getdoc(func).split("Real version:")[0].strip()


def _clamp(limit: int) -> int:
    return max(1, min(limit, MAX_LIMIT))


def _render(result: Any, empty_message: str) -> tuple[str, Any]:
    """Serialize a model / list of models to compact JSON for the LLM."""
    if result is None or result == []:
        return empty_message, result
    data = [r.model_dump(mode="json", exclude_none=True) for r in result] if isinstance(result, list) \
        else result.model_dump(mode="json", exclude_none=True)
    return json.dumps(data, separators=(",", ":")), result


def _tool(func: Callable, wrapper: Callable, description: str | None = None) -> BaseTool:
    return StructuredTool.from_function(
        func=wrapper,
        name=func.__name__,
        description=description or _description(func),
        response_format="content_and_artifact",
    )


# --- Wrappers (same arguments as the retrieval functions, with LLM-safe bounds) -------

def _search_commits(topic: str, repo: str | None = None, component: str | None = None, limit: int = 10,
                    since: date | None = None, until: date | None = None):
    hits = vector_search.search_commits_by_topic(topic, repo=repo, component=component, limit=_clamp(limit),
                                                 since=since, until=until)
    return _render(hits, f"No commits matched topic {topic!r}.")


def _search_prs(topic: str, repo: str | None = None, component: str | None = None, limit: int = 10,
                since: date | None = None, until: date | None = None):
    hits = vector_search.search_prs_by_topic(topic, repo=repo, component=component, limit=_clamp(limit),
                                             since=since, until=until)
    return _render(hits, f"No pull requests matched topic {topic!r}.")


def _search_issues(topic: str, projects: list[str] | None = None, limit: int = 10,
                   since: date | None = None, until: date | None = None):
    hits = issues.search_issues_by_topic(topic, projects=projects, limit=_clamp(limit),
                                         since=since, until=until)
    return _render(hits, f"No Jira issues matched topic {topic!r}.")


def _experts(component: str, limit: int = 5):
    rows = traversal.get_experts_for_component(component, limit=_clamp(limit))
    return _render(rows, f"No experts found; component {component!r} may not exist.")


def _contributors(component: str, since: date | None = None, until: date | None = None):
    rows = traversal.get_component_contributors(component, since=since, until=until)
    return _render(rows, f"No contributors found; component {component!r} may not exist.")


def _activity(name: str, since: date | None = None, until: date | None = None):
    profile = traversal.get_contributor_activity(name, since=since, until=until)
    return _render(profile, f"No contributor matched {name!r}.")


def _cypher(query: str):
    result = _run_cypher(query)
    return result.model_dump_json(exclude_none=True), result


RUN_CYPHER_DESCRIPTION = f"""\
Run a single read-only Cypher query against the contribution graph. Last resort:
use only when no other tool answers the question. Write clauses (CREATE, MERGE,
SET, DELETE, ...) and procedure calls are rejected; results are capped at {DEFAULT_MAX_ROWS} rows.
On failure the result has ok=false and an error message you can use to fix the query.

Graph schema:
{GRAPH_SCHEMA}

Args:
    query: The Cypher query text."""


search_commits_by_topic = _tool(vector_search.search_commits_by_topic, _search_commits)
search_prs_by_topic = _tool(vector_search.search_prs_by_topic, _search_prs)
search_issues_by_topic = _tool(issues.search_issues_by_topic, _search_issues)
get_experts_for_component = _tool(traversal.get_experts_for_component, _experts)
get_component_contributors = _tool(traversal.get_component_contributors, _contributors)
get_contributor_activity = _tool(traversal.get_contributor_activity, _activity)
run_cypher = _tool(_run_cypher, _cypher, description=RUN_CYPHER_DESCRIPTION)

ALL_TOOLS: list[BaseTool] = [
    search_commits_by_topic,
    search_prs_by_topic,
    search_issues_by_topic,
    get_experts_for_component,
    get_component_contributors,
    get_contributor_activity,
    run_cypher,
]
