from fastapi.testclient import TestClient

from app import api
from app.llm.chain import UNSUPPORTED_ANSWER
from app.llm.llm_provider import FakeChatModel

client = TestClient(api.app)


def _use_llm(monkeypatch, *responses):
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel(responses=list(responses)))


def test_chat_returns_answer_with_citations_and_graph(monkeypatch):
    _use_llm(monkeypatch, '{"type": "structural", "component": "cache"}',
             "Ada Park [Contributor1] is the cache expert [Component1].")
    res = client.post("/chat", json={"question": "Who is the expert on the cache component?"})
    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "Ada Park [Contributor1] is the cache expert [Component1]."
    assert set(body["citations"]) == {"Contributor1", "Component1"}
    assert body["citations"]["Contributor1"]["ref_id"] == "c-ada"
    assert body["nodes"] and body["edges"]
    assert isinstance(body["omitted"], dict)


def test_refused_question_has_no_citations(monkeypatch):
    _use_llm(monkeypatch, '{"type": "unsupported"}')
    res = client.post("/chat", json={"question": "Who is the worst developer?", "history": []})
    assert res.status_code == 200
    assert res.json() == {"answer": UNSUPPORTED_ANSWER, "citations": {}, "nodes": [], "edges": [], "omitted": {},
                          "understood_as": None,
                          "evidence": {"route": "unsupported", "route_reason": None, "tool_calls": [], "untraced": [],
                                       "people": [], "empty_reason": (
                              "The question isn't about this repository's contributors or code, so nothing was "
                              "looked up.")}}


def test_empty_question_is_rejected():
    assert client.post("/chat", json={"question": ""}).status_code == 422


def test_pipeline_crash_is_a_502_without_internals(monkeypatch):
    def crash(question, llm, **kwargs):
        raise RuntimeError("neo4j password is hunter2")

    monkeypatch.setattr(api, "answer_question", crash)
    _use_llm(monkeypatch, "{}")  # a configured model: the crash is the point of the test
    res = client.post("/chat", json={"question": "Who knows caching?"})
    assert res.status_code == 502
    assert "hunter2" not in res.text


def test_cors_allows_the_vite_dev_server():
    res = client.options("/chat", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"})
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_a_question_without_a_model_says_so_instead_of_answering(monkeypatch):
    """The fake model with nothing scripted is "no key configured", not an empty answer."""
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel())
    res = client.post("/chat", json={"question": "Who knows the cache?"})

    assert res.status_code == 503
    assert "LLM_API_KEY" in res.json()["detail"]


def test_the_stream_refuses_before_it_starts_without_a_model(monkeypatch):
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel())
    res = client.post("/chat/stream", json={"question": "Who knows the cache?"})

    assert res.status_code == 503


def test_health_says_whether_a_model_is_configured(monkeypatch):
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel())
    assert client.get("/health").json()["model"] == "none"

    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel(responses=["{}"]))
    assert client.get("/health").json()["model"] == "configured"
