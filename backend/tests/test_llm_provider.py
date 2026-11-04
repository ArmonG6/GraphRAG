import pytest
from langchain_core.prompts import ChatPromptTemplate
from pydantic import ValidationError

from app.llm.llm_provider import FakeChatModel, get_chat_model
from app.llm.llm_output_schemas import QueryPlan


def test_returns_scripted_answers_in_order():
    fake = FakeChatModel(responses=["first", "second"])
    assert fake.invoke("a").content == "first"
    assert fake.invoke("b").content == "second"


def test_records_what_it_was_sent():
    fake = FakeChatModel(responses=["ok"])
    fake.invoke("Who knows caching?")
    [messages] = fake.received
    assert messages[-1].content == "Who knows caching?"


def test_running_out_of_answers_fails_loudly():
    fake = FakeChatModel(responses=["only one"])
    fake.invoke("a")
    with pytest.raises(RuntimeError, match="no scripted responses left"):
        fake.invoke("b")


def test_structured_output_parses_json_into_the_schema():
    fake = FakeChatModel(responses=['{"type": "topical", "topic_text": "caching logic"}'])
    plan = fake.with_structured_output(QueryPlan).invoke("Who knows the caching logic?")
    assert plan == QueryPlan(type="topical", topic_text="caching logic")


@pytest.mark.parametrize("bad", ["not json at all", '{"type": "opinion"}', "{}"])
def test_structured_output_rejects_invalid_answers(bad):
    with pytest.raises(ValidationError):
        FakeChatModel(responses=[bad]).with_structured_output(QueryPlan).invoke("q")


def test_works_inside_a_prompt_chain():
    prompt = ChatPromptTemplate.from_messages([("system", "Classify the question."), ("human", "{question}")])
    fake = FakeChatModel(responses=['{"type": "unsupported"}'])
    plan = (prompt | fake.with_structured_output(QueryPlan)).invoke({"question": "What is the weather?"})
    assert plan.type == "unsupported"
    system, human = fake.received[0]
    assert (system.content, human.content) == ("Classify the question.", "What is the weather?")


def test_get_chat_model_defaults_to_fake(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    model = get_chat_model(fake_responses=["hi"])
    assert isinstance(model, FakeChatModel)
    assert model.invoke("q").content == "hi"


def test_get_chat_model_reads_env_var(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", " FAKE ")
    assert isinstance(get_chat_model(), FakeChatModel)


def test_unknown_provider_gives_clear_error(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(ValueError, match="Use 'fake' or 'openrouter'"):
        get_chat_model()


def test_openrouter_needs_a_key(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(ValueError, match="needs LLM_API_KEY"):
        get_chat_model("openrouter")


def test_openrouter_uses_chat_model_env_var(monkeypatch):
    pytest.importorskip("langchain_openai")
    monkeypatch.setenv("LLM_API_KEY", "sk-or-test")
    monkeypatch.setenv("CHAT_MODEL", "openai/gpt-5-mini")
    model = get_chat_model("openrouter")
    assert model.model_name == "openai/gpt-5-mini"
    assert model.openai_api_base == "https://openrouter.ai/api/v1"
