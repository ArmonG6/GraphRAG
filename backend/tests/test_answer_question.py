from app.llm import chain
from app.llm.chain import DEMO_EXAMPLES, UNSUPPORTED_ANSWER, answer_question, run_demo
from app.llm.llm_provider import FakeChatModel


def test_answer_question_returns_full_final_state():
    llm = FakeChatModel(responses=['{"type": "structural", "component": "cache"}',
                                   "Ada Park [Contributor1] is the cache expert [Component1]."])
    state = answer_question("Who is the expert on the cache component?", llm)
    assert state["question"] == "Who is the expert on the cache component?"
    assert state["plan"].component == "cache"
    assert state["experts"] and state["context"].citations
    assert state["answer"].grounded


def test_answer_question_without_llm_uses_configured_model(monkeypatch):
    used = []

    def fake_get_chat_model():
        model = FakeChatModel(responses=['{"type": "unsupported"}'])
        used.append(model)
        return model

    monkeypatch.setattr(chain, "get_chat_model", fake_get_chat_model)
    state = answer_question("What's the weather?")
    assert len(used) == 1
    assert state["answer"].text == UNSUPPORTED_ANSWER


def test_demo_prints_an_answer_for_every_example():
    lines = []
    run_demo(out=lines.append)
    text = "\n".join(lines)
    for question, _, _ in DEMO_EXAMPLES:
        assert f"=== {question}" in text
    assert text.count("answer:    ") == len(DEMO_EXAMPLES)
    assert "[Contributor1] -> c-ada (Ada Park)" in text
    assert "invalid tags" not in text  # the scripted demo answers only cite real tags


def test_demo_output_is_plain_ascii():
    # Windows consoles can fail on non-ASCII characters; keep the demo printable everywhere.
    lines = []
    run_demo(out=lines.append)
    assert all(line.isascii() for line in lines)
