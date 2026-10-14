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
from typing import Any, Callable

from langchain_core.tools import BaseTool, StructuredTool

from retrieval import traversal, vector_search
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

def _search_commits(topic: str, repo: str | None = None, component: str | None = None, limit: int = 10):
    hits = vector_search.search_commits_by_topic(topic, repo=repo, component=component, limit=_clamp(limit))
    return _render(hits, f"No commits matched topic {topic!r}.")


def _search_prs(topic: str, repo: str | None = None, component: str | None = None, limit: int = 10):
    hits = vector_search.search_prs_by_topic(topic, repo=repo, component=component, limit=_clamp(limit))
    return _render(hits, f"No pull requests matched topic {topic!r}.")


def _experts(component: str, limit: int = 5):
    rows = traversal.get_experts_for_component(component, limit=_clamp(limit))
    return _render(rows, f"No experts found; component {component!r} may not exist.")


def _contributors(component: str):
    rows = traversal.get_component_contributors(component)
    return _render(rows, f"No contributors found; component {component!r} may not exist.")


def _activity(name: str):
    profile = traversal.get_contributor_activity(name)
    return _render(profile, f"No contributor matched {name!r}.")


def _cypher(query: str):
    result = _run_cypher(query)
    return result.model_dump_json(exclude_none=True), result


# Plain string, not an f-string: the schema below is full of {braces}.
RUN_CYPHER_DESCRIPTION = """\
Run a single read-only Cypher query against the contribution graph. Last resort:
use only when no other tool answers the question. Write clauses (CREATE, MERGE,
SET, DELETE, ...) and procedure calls are rejected; results are capped at MAX_ROWS rows.
On failure the result has ok=false and an error message you can use to fix the query.

Graph schema:
  (:Contributor {contributor_id, display_name, github_login, is_bot, first_active, last_active})
  (:Commit {sha, message, summary, committed_at, additions, deletions, is_merge, is_excluded})
  (:PullRequest {pr_key, number, title, summary, created_at, merged_at})
  (:Issue) (:File {file_key, path}) (:Component {component_key, name, path_prefix})
  (:Symbol) (:Repository) (:Identity)
  (Contributor)-[:AUTHORED]->(Commit)
  (Contributor)-[:OPENED]->(PullRequest)
  (Contributor)-[:REVIEWED {state, submitted_at}]->(PullRequest)
  (Contributor)-[:REPORTED]->(Issue)
  (Contributor)-[:HAS_IDENTITY]->(Identity)
  (Contributor)-[:EXPERT_IN {score, commit_count, lines_changed, review_count, last_active}]->(Component)
  (PullRequest)-[:INCLUDES]->(Commit)
  (PullRequest)-[:CLOSES]->(Issue)
  (Commit)-[:MODIFIES {added, deleted, change_type}]->(File)
  (File)-[:DEFINES]->(Symbol)
  (File)-[:BELONGS_TO]->(Component)-[:PART_OF]->(Repository)
Exclude noise with `WHERE NOT c.is_excluded` on commits and `NOT p.is_bot` on contributors.

Args:
    query: The Cypher query text.""".replace("MAX_ROWS", str(DEFAULT_MAX_ROWS))


search_commits_by_topic = _tool(vector_search.search_commits_by_topic, _search_commits)
search_prs_by_topic = _tool(vector_search.search_prs_by_topic, _search_prs)
get_experts_for_component = _tool(traversal.get_experts_for_component, _experts)
get_component_contributors = _tool(traversal.get_component_contributors, _contributors)
get_contributor_activity = _tool(traversal.get_contributor_activity, _activity)
run_cypher = _tool(_run_cypher, _cypher, description=RUN_CYPHER_DESCRIPTION)

ALL_TOOLS: list[BaseTool] = [
    search_commits_by_topic,
    search_prs_by_topic,
    get_experts_for_component,
    get_component_contributors,
    get_contributor_activity,
    run_cypher,
]
