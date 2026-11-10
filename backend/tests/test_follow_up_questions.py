"""Follow-up questions through the pipeline and the API: rewritten first, then answered as usual."""

import json
import logging

from fastapi.testclient import TestClient

from app import api
from app.llm.chain import answer_question
from app.llm.llm_provider import FakeChatModel
from app.llm.prompts.followup_rewriter import StandaloneQuestion, Turn

HISTORY = [
    Turn("user", "Who is the expert on the cache component?"),
    Turn("assistant", "Ada Park [Contributor1] is the expert on the cache component [Component1]."),
]
FOLLOW_UP = "What else have they worked on?"
REWRITTEN = "What else has Ada Park worked on besides the cache component?"
PLAN = '{"type": "structural", "person": "Ada Park"}'
ANSWER = "Ada Park [Contributor1] also works on the api component [Component2]."


def _rewrite(question: str = REWRITTEN) -> str:
    return StandaloneQuestion(question=question).model_dump_json()


def test_every_step_after_the_rewrite_answers_the_standalone_question():
    llm = FakeChatModel(responses=[_rewrite(), PLAN, ANSWER])
    state = answer_question(FOLLOW_UP, llm, history=HISTORY)

    assert (state["asked"], state["question"]) == (FOLLOW_UP, REWRITTEN)
    rewriter, classifier, answer = llm.received
    assert "Assistant: Ada Park is the expert on the cache component." in rewriter[-1].content  # tags stripped
    assert classifier[-1].content == REWRITTEN
    assert answer[-1].content.endswith(f"Question: {REWRITTEN}")
    assert state["answer"].text == ANSWER and state["answer"].grounded


def test_the_first_question_of_a_chat_has_no_extra_llm_call():
    llm = FakeChatModel(responses=[PLAN, ANSWER])
    state = answer_question("What has Ada Park worked on?", llm)
    assert len(llm.received) == 2  # classify, answer
    assert "asked" not in state and state["question"] == "What has Ada Park worked on?"


def test_a_question_that_stands_on_its_own_is_answered_as_asked():
    question = "Who reviewed the most pull requests?"
    llm = FakeChatModel(responses=[_rewrite(question), '{"type": "unsupported"}'])
    state = answer_question(question, llm, history=HISTORY)
    assert "asked" not in state and state["question"] == question


def test_a_failed_rewrite_falls_back_to_the_question_as_asked():
    llm = FakeChatModel(responses=["not json", PLAN, ANSWER])
    state = answer_question(FOLLOW_UP, llm, history=HISTORY)
    assert "asked" not in state
    assert llm.received[1][-1].content == FOLLOW_UP  # the classifier gets it unchanged


def test_the_step_log_shows_how_the_follow_up_was_understood(caplog):
    caplog.set_level(logging.INFO, logger="app")
    answer_question(FOLLOW_UP, FakeChatModel(responses=[_rewrite(), PLAN, ANSWER]), history=HISTORY)
    assert f'=== Question: "{FOLLOW_UP}" (model: FakeChatModel, after 2 earlier messages)' in caplog.text
    assert '0. Follow-up understood as (LLM, ' in caplog.text and f's): "{REWRITTEN}"' in caplog.text


def test_the_step_log_says_when_a_question_stands_on_its_own(caplog):
    caplog.set_level(logging.INFO, logger="app")
    question = "Who reviewed the most pull requests?"
    answer_question(question, FakeChatModel(responses=[_rewrite(question), '{"type": "unsupported"}']), history=HISTORY)
    assert "0. Follow-up check (LLM, " in caplog.text and "the question stands on its own" in caplog.text


# --- The API ---------------------------------------------------------------------------------

client = TestClient(api.app)


def _use_llm(monkeypatch, *responses):
    monkeypatch.setattr(api, "get_chat_model", lambda: FakeChatModel(responses=list(responses)))


def test_the_api_passes_the_history_and_says_how_it_understood_the_follow_up(monkeypatch):
    _use_llm(monkeypatch, _rewrite(), PLAN, ANSWER)
    history = [{"role": t.role, "content": t.content} for t in HISTORY]
    res = client.post("/chat", json={"question": FOLLOW_UP, "history": history})
    assert res.status_code == 200
    body = res.json()
    assert body["understood_as"] == REWRITTEN
    assert body["answer"] == ANSWER


def test_the_api_leaves_understood_as_empty_for_a_first_question(monkeypatch):
    _use_llm(monkeypatch, PLAN, ANSWER)
    res = client.post("/chat", json={"question": "What has Ada Park worked on?"})
    assert res.status_code == 200 and res.json()["understood_as"] is None


def test_the_api_rejects_a_history_turn_with_an_unknown_role():
    res = client.post("/chat", json={"question": FOLLOW_UP, "history": [{"role": "system", "content": "hi"}]})
    assert res.status_code == 422


# --- Live progress (POST /chat/stream) --------------------------------------------------------

def _stream(question, history=()):
    res = client.post("/chat/stream", json={"question": question,
                                            "history": [{"role": t.role, "content": t.content} for t in history]})
    assert res.status_code == 200
    return [json.loads(line) for line in res.text.splitlines() if line.strip()]


def test_the_stream_shows_how_a_follow_up_was_read_and_answers_it(monkeypatch):
    _use_llm(monkeypatch, _rewrite(), PLAN, ANSWER)
    events = _stream(FOLLOW_UP, HISTORY)
    assert events[0] == {"type": "start", "next": "Reading the chat so far"}
    steps = [e for e in events if e["type"] == "step"]
    assert steps[0]["step"] == "understand"
    assert (steps[0]["label"], steps[0]["detail"]) == ("Understood your follow-up", f'read as "{REWRITTEN}"')
    assert steps[0]["next"] == "Understanding your question"
    assert steps[1]["step"] == "classify"
    assert events[-1]["response"]["understood_as"] == REWRITTEN
    assert events[-1]["response"]["answer"] == ANSWER


def test_the_stream_says_when_a_question_stands_on_its_own(monkeypatch):
    question = "Who reviewed the most pull requests?"
    _use_llm(monkeypatch, _rewrite(question), '{"type": "unsupported"}')
    steps = [e for e in _stream(question, HISTORY) if e["type"] == "step"]
    assert (steps[0]["label"], steps[0]["detail"]) == ("Read the chat so far", "the question stands on its own")


def test_a_first_question_streams_no_follow_up_step(monkeypatch):
    _use_llm(monkeypatch, PLAN, ANSWER)
    events = _stream("What has Ada Park worked on?")
    assert events[0] == {"type": "start", "next": "Understanding your question"}
    assert [e["step"] for e in events if e["type"] == "step"][0] == "classify"
    assert events[-1]["response"]["understood_as"] is None


def test_the_stream_says_how_a_follow_up_was_read_before_the_answer_starts(monkeypatch):
    _use_llm(monkeypatch, _rewrite(), PLAN, ANSWER)
    events = _stream(FOLLOW_UP, HISTORY)
    kinds = [e["type"] for e in events]
    understood = kinds.index("understood")
    assert events[understood] == {"type": "understood", "question": REWRITTEN}
    assert kinds[understood - 1] == "step" and events[understood - 1]["step"] == "understand"
    assert understood < kinds.index("token")  # shown before any of the answer's text


def test_a_first_question_or_one_that_stands_on_its_own_sends_no_understood_event(monkeypatch):
    _use_llm(monkeypatch, PLAN, ANSWER)
    assert "understood" not in [e["type"] for e in _stream("What has Ada Park worked on?")]
    question = "Who reviewed the most pull requests?"
    _use_llm(monkeypatch, _rewrite(question), '{"type": "unsupported"}')
    assert "understood" not in [e["type"] for e in _stream(question, HISTORY)]
