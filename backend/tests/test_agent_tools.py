import json

import pytest
from langchain_core.messages import ToolMessage

from app.llm import agent_tools
from retrieval.models import ContributorProfile, ExpertRow, QueryResult

EXPECTED = {
    "search_commits_by_topic": {"topic", "repo", "component", "limit", "since", "until"},
    "search_prs_by_topic": {"topic", "repo", "component", "limit", "since", "until"},
    "search_issues_by_topic": {"topic", "projects", "limit", "since", "until"},
    "get_experts_for_component": {"component", "limit"},
    "get_component_contributors": {"component", "since", "until"},
    "get_contributor_activity": {"name", "since", "until"},
    "run_cypher": {"query"},
}


def _call(tool, **args) -> ToolMessage:
    """Invoke a tool the way an LLM tool call does, so the artifact is returned too."""
    return tool.invoke({"type": "tool_call", "id": "call-1", "name": tool.name, "args": args})


def test_every_tool_has_expected_name_and_arguments():
    assert {t.name: set(t.args) for t in agent_tools.ALL_TOOLS} == EXPECTED


@pytest.mark.parametrize("tool", agent_tools.ALL_TOOLS, ids=lambda t: t.name)
def test_descriptions_are_present_and_hide_implementation_notes(tool):
    assert len(tool.description) > 100
    assert "Real version" not in tool.description
    assert "Args:" in tool.description


def test_run_cypher_description_includes_schema_and_row_cap():
    assert "(Contributor)-[:EXPERT_IN" in agent_tools.run_cypher.description
    assert "capped at 100 rows" in agent_tools.run_cypher.description


def test_tool_returns_json_for_llm_and_models_for_code():
    msg = _call(agent_tools.get_experts_for_component, component="cache")
    rows = json.loads(msg.content)
    assert [r["contributor"]["contributor_id"] for r in rows] == ["c-ada", "c-sam"]
    assert all(isinstance(r, ExpertRow) for r in msg.artifact)


def test_profile_tool_returns_single_model():
    msg = _call(agent_tools.get_contributor_activity, name="ada")
    assert json.loads(msg.content)["contributor"]["display_name"] == "Ada Park"
    assert isinstance(msg.artifact, ContributorProfile)


def test_empty_results_give_a_readable_message():
    msg = _call(agent_tools.get_contributor_activity, name="Grace Hopper")
    assert msg.content == "No contributor matched 'Grace Hopper'."
    assert msg.artifact is None
    assert "may not exist" in _call(agent_tools.get_experts_for_component, component="billing").content


def test_limit_is_clamped_for_llm_callers(monkeypatch):
    seen = {}

    def fake_experts(component, limit):
        seen["limit"] = limit
        return []

    monkeypatch.setattr(agent_tools.traversal, "get_experts_for_component", fake_experts)
    _call(agent_tools.get_experts_for_component, component="cache", limit=10_000)
    assert seen["limit"] == agent_tools.MAX_LIMIT


def test_run_cypher_tool_rejects_writes_and_returns_query_result():
    msg = _call(agent_tools.run_cypher, query="MATCH (n) DETACH DELETE n")
    assert isinstance(msg.artifact, QueryResult)
    assert json.loads(msg.content)["error"]["kind"] == "rejected"
