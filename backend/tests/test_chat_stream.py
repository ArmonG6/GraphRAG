import json

from fastapi.testclient import TestClient

from app import api
from app.llm import chain
from app.llm.chain import QUERY_FAILED_ANSWER, UNSUPPORTED_ANSWER
from app.llm.llm_provider import FakeChatModel
from retrieval.models import QueryError, QueryResult

client = TestClient(api.app)


def _use_llm(monkeypatch, *responses):
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel(responses=list(responses)))


def _events(question):
    res = client.post("/chat/stream", json={"question": question})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/x-ndjson")
    return [json.loads(line) for line in res.text.splitlines() if line.strip()]


def test_stream_reports_each_step_then_the_same_answer_as_chat(monkeypatch):
    llm = ('{"type": "structural", "component": "cache"}', "Ada Park [Contributor1] is the cache expert [Component1].")
    _use_llm(monkeypatch, *llm)
    events = _events("Who is the expert on the cache component?")

    assert events[0] == {"type": "start", "next": "Understanding your question"}
    steps = [e for e in events if e["type"] == "step"]
    assert [s["step"] for s in steps] == ["classify", "retrieve_structural", "assemble", "generate"]
    assert steps[0]["detail"] == 'looking up the "cache" component'
    assert steps[1]["detail"].startswith("found ")
    assert [s["next"] for s in steps] == ["Looking up the contribution graph", "Gathering the evidence",
                                          "Writing the answer", None]
    assert all(isinstance(s["seconds"], float) for s in steps)

    final = events[-1]
    assert final["type"] == "answer"
    _use_llm(monkeypatch, *llm)
    chat = client.post("/chat", json={"question": "Who is the expert on the cache component?"}).json()
    assert _without_timings(final["response"]) == _without_timings(chat)
    assert [c["tool"] for c in final["response"]["evidence"]["tool_calls"]] == [
        "get_experts_for_component", "get_component_contributors"]


def _without_timings(response):
    """A response without its lookups' timings, which differ from one run to the next."""
    for call in response["evidence"]["tool_calls"]:
        call.pop("duration_ms")
    return response


def test_topic_question_says_what_it_searched_for(monkeypatch):
    _use_llm(monkeypatch, '{"type": "topical", "topic_text": "caching logic"}', "Ada knows it [Contributor1].")
    steps = [e for e in _events("Who knows the caching logic?") if e["type"] == "step"]
    assert steps[0]["detail"] == 'looking for work on "caching logic"'
    assert steps[0]["next"] == "Searching commits and pull requests"
    assert "commit" in steps[1]["detail"] and "pull request" in steps[1]["detail"]


def test_refused_question_stops_after_two_steps(monkeypatch):
    _use_llm(monkeypatch, '{"type": "unsupported"}')
    events = _events("Who is the worst developer?")
    steps = [e for e in events if e["type"] == "step"]
    assert [s["step"] for s in steps] == ["classify", "unsupported"]
    assert steps[-1]["next"] is None
    assert events[-1]["response"]["answer"] == UNSUPPORTED_ANSWER


def test_crash_mid_stream_ends_with_an_error_event_without_internals(monkeypatch):
    def crash(question, llm, **kwargs):
        yield {"type": "start", "next": "Understanding your question"}
        raise RuntimeError("neo4j password is hunter2")

    monkeypatch.setattr(api, "stream_question", crash)
    _use_llm(monkeypatch, "{}")  # a configured model: the crash is the point of the test
    res = client.post("/chat/stream", json={"question": "Who knows caching?"})
    lines = [json.loads(line) for line in res.text.splitlines() if line.strip()]
    assert lines[0]["type"] == "start"
    assert lines[-1] == {"type": "error", "message": api.FAILED_DETAIL}
    assert "hunter2" not in res.text


def test_stream_rejects_an_empty_question():
    assert client.post("/chat/stream", json={"question": ""}).status_code == 422


QUERY = "MATCH (p:Contributor)-[:AUTHORED]->(c:Commit) RETURN p.name AS person, count(c) AS commits"


def test_whole_repository_question_runs_a_written_query(monkeypatch):
    rows = [{"person": "Ada Park", "commits": 3}]
    monkeypatch.setattr(chain, "run_cypher", lambda query: QueryResult(ok=True, query=query, columns=["person", "commits"], rows=rows))
    _use_llm(monkeypatch, '{"type": "query"}', json.dumps({"query": QUERY}), "Ada Park made the most commits [Row1].")
    events = _events("Who has the most commits?")
    steps = [e for e in events if e["type"] == "step"]
    assert [s["step"] for s in steps] == ["classify", "retrieve_by_query", "assemble", "generate"]
    assert steps[0]["detail"] == "looking at the whole repository"
    assert steps[0]["next"] == "Writing and running a query on the contribution graph"
    assert steps[1]["detail"] == "found 1 row"
    assert events[-1]["response"]["answer"] == "Ada Park made the most commits [Row1]."


def test_a_query_that_finds_nothing_is_still_answered(monkeypatch):
    monkeypatch.setattr(chain, "run_cypher", lambda query: QueryResult(ok=True, query=query, columns=["person"], rows=[]))
    _use_llm(monkeypatch, '{"type": "query"}', json.dumps({"query": QUERY}), "The query found nobody.")
    steps = [e for e in _events("Who has the most commits?") if e["type"] == "step"]
    assert steps[1]["detail"] == "found no rows"
    assert (steps[-1]["label"], steps[-1]["detail"]) == ("Wrote the answer", "explains what the query looked for")


def test_a_query_that_cant_run_ends_with_the_standard_reply(monkeypatch):
    failed = QueryResult(ok=False, query=QUERY, error=QueryError(kind="connection", message="Neo4j is unreachable"))
    monkeypatch.setattr(chain, "run_cypher", lambda query: failed)
    _use_llm(monkeypatch, '{"type": "query"}', json.dumps({"query": QUERY}))
    events = _events("Who has the most commits?")
    steps = [e for e in events if e["type"] == "step"]
    assert [s["step"] for s in steps] == ["classify", "retrieve_by_query", "query_failed"]
    assert steps[1]["detail"] == "the query couldn't be run" and steps[1]["next"] == "Preparing a reply"
    assert "unreachable" not in json.dumps(events)
    assert events[-1]["response"]["answer"] == QUERY_FAILED_ANSWER


def test_answer_text_streams_word_by_word_and_matches_the_final_answer(monkeypatch):
    answer = "Ada Park [Contributor1] is the cache expert [Component1]."
    _use_llm(monkeypatch, '{"type": "structural", "component": "cache"}', answer)
    events = _events("Who is the expert on the cache component?")
    kinds = [e["type"] for e in events]

    tokens = [e["text"] for e in events if e["type"] == "token"]
    assert len(tokens) > 3                                   # a few words at a time, not all at once
    assert "".join(tokens) == answer == events[-1]["response"]["answer"]
    assert all("structural" not in t for t in tokens)         # the classifier's JSON is never sent

    # The tags it may cite arrive before the first word, and the words before the answer step ends.
    citations = next(e for e in events if e["type"] == "citations")["citations"]
    assert citations["Contributor1"]["title"] == "Ada Park"
    generate = next(i for i, e in enumerate(events) if e.get("step") == "generate")
    assert kinds.index("citations") < kinds.index("token") < generate


def test_refused_question_streams_no_answer_text(monkeypatch):
    _use_llm(monkeypatch, '{"type": "unsupported"}')
    kinds = {e["type"] for e in _events("Who is the worst developer?")}
    assert "token" not in kinds and "citations" not in kinds
