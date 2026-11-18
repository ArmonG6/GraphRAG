"""The evidence pack: every lookup made for a question, traceable to the answer's citations."""

import json

import pytest
from fastapi.testclient import TestClient

from app import api
from app.llm import chain
from app.llm.chain import answer_question, evidence_for
from app.llm.context_assembly import Citation
from app.llm.evidence import ToolCall, ToolCallLog, error_text, returned_ids, untraced_citations
from app.llm.llm_provider import FakeChatModel
from retrieval import stub_data
from retrieval.models import QueryError, QueryResult

QUERY = "MATCH (p:Contributor)-[:EXPERT_IN]->(c:Component) RETURN c.name AS component, p.name AS expert"


def _evidence(question, *responses):
    state = answer_question(question, FakeChatModel(responses=list(responses)))
    return evidence_for(state), state


def _query(q: str) -> str:
    return json.dumps({"query": q})


# --- Each kind of question ----------------------------------------------------------------

def test_a_topic_question_records_the_searches_and_expert_lookups():
    evidence, state = _evidence(
        "Who knows the caching logic?",
        '{"type": "topical", "topic_text": "caching logic"}',
        "Ada Park [Contributor1] knows the caching logic best [Component1]; Sam Lee [Contributor2] reviewed it [PR1].",
    )
    assert evidence.route == "topical" and evidence.empty_reason is None
    tools = [c.tool for c in evidence.tool_calls]
    # The Jira issue search runs next to the commits: the fake data has no Jira, so it finds nothing.
    assert tools[:3] == ["search_commits_by_topic", "search_prs_by_topic", "search_issues_by_topic"]
    assert evidence.tool_calls[2].result_count == 0
    assert set(tools[3:]) == {"get_experts_for_component"}
    assert all(c.step == "retrieve_topical" and c.error is None and c.duration_ms >= 0 for c in evidence.tool_calls)

    search = evidence.tool_calls[0]
    assert search.inputs == {"topic": "caching logic"}  # no repo or component given: left out, not null
    assert search.result_count == len(state["commit_hits"])
    hit = state["commit_hits"][0]
    assert {hit.sha, hit.author.contributor_id, *hit.file_keys, *hit.component_keys} <= set(search.returned_ids)
    assert evidence.untraced == []  # every cited fact came from one of these calls


def test_a_component_lookup_records_its_expert_and_contributor_lookups():
    evidence, state = _evidence(
        "Who is the expert on the cache component?",
        '{"type": "structural", "component": "cache"}',
        "Ada Park [Contributor1] is the cache expert [Component1].",
    )
    assert evidence.route == "structural"
    experts, contributors = evidence.tool_calls
    assert (experts.tool, experts.inputs) == ("get_experts_for_component", {"component": "acme/shop:cache"})
    assert (contributors.tool, contributors.inputs) == ("get_component_contributors", {"component": "acme/shop:cache"})
    assert experts.result_count == len(state["experts"])
    assert "c-ada" in experts.returned_ids and "acme/shop:cache" in experts.returned_ids
    assert evidence.untraced == []


def test_a_person_lookup_records_the_profile_and_what_it_holds():
    evidence, state = _evidence(
        "What has Ada worked on?",
        '{"type": "structural", "person": "Ada"}',
        "Ada Park [Contributor1] works on the cache [Component1].",
    )
    call, person_issues = evidence.tool_calls
    assert (call.tool, call.inputs, call.result_count) == ("get_contributor_activity", {"name": "Ada"}, 1)
    assert person_issues.tool == "issues_for_person"  # the fake data has no Jira: nothing, but looked up
    profile = state["profile"]
    assert profile.contributor.contributor_id in call.returned_ids
    assert {c.sha for c in profile.recent_commits} <= set(call.returned_ids)
    assert evidence.untraced == []


def test_an_unknown_component_searched_as_a_topic_keeps_its_step():
    evidence, _ = _evidence(
        "Who knows the caching component?",
        '{"type": "structural", "component": "caching"}',
        "Ada Park [Contributor1] knows it [Component1].",
    )
    assert evidence.route == "topical"  # how it was looked up in the end
    assert evidence.tool_calls[0].tool == "search_commits_by_topic"
    assert {c.step for c in evidence.tool_calls} == {"retrieve_structural"}


def test_a_written_query_records_each_attempt_with_its_error(monkeypatch):
    results = [QueryResult(ok=False, query=QUERY, error=QueryError(kind="syntax", message="Invalid input 'RETRUN'")),
               QueryResult(ok=True, query=QUERY, columns=["component", "expert"],
                           rows=[{"component": "cache", "expert": "Ada Park"}, {"component": "api", "expert": "Sam Lee"}])]
    monkeypatch.setattr(chain, "run_cypher", lambda query: results.pop(0))
    evidence, _ = _evidence(
        "If Ada left, which components would have no other expert?",
        '{"type": "query", "person": "Ada"}', _query(QUERY), _query(QUERY), "Two components [Row1] [Row2].",
    )
    assert evidence.route == "query"
    profile, failed, ok = evidence.tool_calls
    assert (profile.tool, profile.inputs) == ("get_contributor_activity", {"name": "Ada"})  # who "Ada" is
    assert (failed.tool, failed.inputs, failed.result_count) == ("run_cypher", {"query": QUERY}, 0)
    assert failed.error == "syntax: Invalid input 'RETRUN'"
    assert ok.error is None and ok.returned_ids == ["row 1", "row 2"]
    assert evidence.untraced == []


# --- Nothing looked up ----------------------------------------------------------------------

def test_a_refused_question_has_an_empty_pack_with_the_reason():
    evidence, _ = _evidence("Who is the worst developer?", '{"type": "unsupported"}')
    assert evidence.route == "unsupported" and evidence.tool_calls == []
    assert evidence.empty_reason.startswith("The question isn't about this repository")


def test_a_question_no_query_could_be_written_for_says_so(monkeypatch):
    monkeypatch.setattr(chain, "run_cypher", lambda query: pytest.fail("nothing should run"))
    evidence, _ = _evidence("Which components does only one person understand?", '{"type": "query"}', '{"query": ""}')
    assert evidence.route == "query" and evidence.tool_calls == []
    assert evidence.empty_reason == "No query could be written for this question, so nothing was looked up."


# --- No secrets ----------------------------------------------------------------------------

@pytest.mark.parametrize("kind, message", [
    ("connection", "Couldn't connect to bolt://neo4j:hunter2@db.internal:7687"),
    ("internal", "KeyError at C:\\secrets\\neo4j.env: NEO4J_PASSWORD=hunter2"),
])
def test_errors_that_could_hold_connection_details_are_replaced(monkeypatch, kind, message):
    monkeypatch.setattr(chain, "run_cypher", lambda query: QueryResult(ok=False, query=query,
                                                                       error=QueryError(kind=kind, message=message)))
    evidence, _ = _evidence("Which components does only one person understand?", '{"type": "query"}', _query(QUERY))
    [call] = evidence.tool_calls
    assert call.error.startswith(f"{kind}: ") and "hunter2" not in evidence.model_dump_json()
    assert "bolt://" not in evidence.model_dump_json() and "NEO4J" not in evidence.model_dump_json()


@pytest.mark.parametrize("kind", ["rejected", "syntax", "timeout", "database"])
def test_errors_about_the_query_itself_are_shown_as_they_are(kind):
    result = QueryResult(ok=False, query=QUERY, error=QueryError(kind=kind, message="Unknown label Foo"))
    assert error_text(result) == f"{kind}: Unknown label Foo"


# --- The helpers ------------------------------------------------------------------------------

def test_returned_ids_of_a_pull_request_include_its_people_and_commits():
    pr = stub_data.PULL_REQUESTS[0]
    ids = returned_ids([pr])
    assert ids[0] == pr.pr_key
    assert {pr.author.contributor_id, *(r.contributor_id for r in pr.reviewers), *pr.commit_shas,
            *pr.component_keys} <= set(ids)
    assert len(ids) == len(set(ids))  # no repeats


def test_a_cited_fact_no_lookup_returned_is_flagged():
    call = ToolCall(tool="get_experts_for_component", reason="r", step="retrieve_structural", inputs={}, result_count=1,
                    returned_ids=["c-ada", "acme/shop:cache"], duration_ms=1)
    cited = [Citation(label="Contributor1", kind="contributor", ref_id="c-ada", title="Ada Park"),
             Citation(label="Contributor2", kind="contributor", ref_id="c-zed", title="Zed"),
             Citation(label="Row1", kind="row", ref_id="1", title="cache")]
    assert untraced_citations(cited, [call]) == ["Contributor2", "Row1"]


def test_a_tool_call_log_records_inputs_without_empty_ones():
    calls = ToolCallLog("retrieve_topical")
    assert calls.run("search_commits_by_topic", lambda topic, repo, component: [], reason="Find x.",
                     topic="x", repo=None, component=None) == []
    [call] = calls.calls
    assert (call.reason, call.inputs, call.result_count, call.returned_ids) == ("Find x.", {"topic": "x"}, 0, [])


# --- The API -------------------------------------------------------------------------------------

def test_chat_returns_the_evidence_pack(monkeypatch):
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel(responses=[
        '{"type": "structural", "component": "cache"}', "Ada Park [Contributor1] is the cache expert [Component1]."]))
    body = TestClient(api.app).post("/chat", json={"question": "Who is the expert on the cache component?"}).json()
    evidence = body["evidence"]
    assert evidence["route"] == "structural" and evidence["untraced"] == []
    assert [c["tool"] for c in evidence["tool_calls"]] == ["get_experts_for_component", "get_component_contributors"]
    assert set(evidence["tool_calls"][0]) == {"tool", "reason", "step", "inputs", "result_count", "returned_ids",
                                              "duration_ms", "error"}


def test_the_stream_sends_each_steps_lookups_and_the_route_reason_as_it_goes():
    # So the chat can show them while the answer streams in, before the evidence pack arrives.
    from app.llm.progress import stream_question
    llm = FakeChatModel(responses=[
        '{"reason": "Names a component, so look up its experts.", "type": "structural", "component": "cache"}',
        "Ada Park [Contributor1] is the cache expert [Component1]."])
    events = list(stream_question("Who is the expert on the cache component?", llm))
    steps = {e["step"]: e for e in events if e["type"] == "step"}
    assert steps["classify"]["reason"] == "Names a component, so look up its experts."
    assert all("reason" not in e for name, e in steps.items() if name != "classify")
    assert [c["tool"] for c in steps["retrieve_structural"]["lookups"]] == [
        "get_experts_for_component", "get_component_contributors"]
    assert all(e["lookups"] == [] for name, e in steps.items() if name != "retrieve_structural")
    # The same lookups the evidence pack lists at the end.
    final = evidence_for(events[-1]["state"])
    assert steps["retrieve_structural"]["lookups"] == [c.model_dump(mode="json") for c in final.tool_calls]
