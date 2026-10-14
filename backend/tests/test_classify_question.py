import logging

import pytest

from app.llm.llm_provider import FakeChatModel
from app.llm.prompts.user_query_classifier import classify_question
from app.llm.llm_output_schemas import QueryPlan


def _classify(answer: str, question: str = "Who knows the caching logic?"):
    fake = FakeChatModel(responses=[answer])
    return classify_question(question, fake), fake


def test_scripted_answer_becomes_query_plan():
    plan, _ = _classify('{"type": "topical", "topic_text": "caching logic"}')
    assert plan == QueryPlan(type="topical", topic_text="caching logic")


def test_question_is_last_message_sent_to_llm():
    _, fake = _classify('{"type": "unsupported"}', "  What's the weather?  ")
    assert fake.received[0][-1].content == "What's the weather?"


@pytest.mark.parametrize("question", ["", "   ", "\n\t"])
def test_empty_question_is_unsupported_without_calling_llm(question):
    fake = FakeChatModel(responses=[])
    assert classify_question(question, fake) == QueryPlan(type="unsupported")
    assert fake.received == []


@pytest.mark.parametrize("bad", ["not json at all", '{"type": "opinion"}', "{}"])
def test_invalid_llm_output_falls_back_to_unsupported_and_logs(bad, caplog):
    with caplog.at_level(logging.WARNING):
        plan, _ = _classify(bad)
    assert plan == QueryPlan(type="unsupported")
    assert "classification failed" in caplog.text


def test_llm_error_falls_back_to_unsupported():
    fake = FakeChatModel(responses=[])  # raises "no scripted responses left"
    assert classify_question("Who knows caching?", fake) == QueryPlan(type="unsupported")


def test_blank_fields_become_empty_and_text_is_trimmed():
    plan, _ = _classify('{"type": "structural", "component": "  cache ", "person": "", "repo": "   "}')
    assert plan == QueryPlan(type="structural", component="cache")


def test_topical_without_topic_uses_the_question():
    plan, _ = _classify('{"type": "topical", "topic_text": " "}', "Who worked on retries?")
    assert plan.topic_text == "Who worked on retries?"


def test_non_topical_plan_drops_stray_topic():
    plan, _ = _classify('{"type": "structural", "component": "cache", "topic_text": "cache"}')
    assert plan == QueryPlan(type="structural", component="cache")


def test_other_fields_survive_cleanup():
    plan, _ = _classify(
        '{"type": "topical", "topic_text": "image uploads", "repo": "acme/shop", '
        '"component": "storage", "person": "Samantha", "time_range": "since August"}'
    )
    assert plan == QueryPlan(type="topical", topic_text="image uploads", repo="acme/shop",
                             component="storage", person="Samantha", time_range="since August")
