import io
import re
import logging
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import api
from app.llm.chain import answer_question, describe_plan
from app.llm.llm_output_schemas import QueryPlan
from app.llm.llm_provider import FakeChatModel

TOPICAL = '{"type": "topical", "topic_text": "caching logic"}'
ANSWER = "Ada Park [Contributor1] knows the caching logic best [Component1]."


@contextmanager
def step_log(level):
    """The step log the API prints, captured; the loggers are put back afterwards."""
    stream = io.StringIO()
    loggers = [logging.getLogger(name) for name in ("app", "retrieval")]
    levels = [logger.level for logger in loggers]
    handler = api.configure_step_log(level, stream=stream)
    try:
        yield stream
    finally:
        for logger, level_before in zip(loggers, levels):
            logger.removeHandler(handler)
            logger.setLevel(level_before)


def test_a_topic_question_logs_each_step():
    with step_log("INFO") as out:
        answer_question("Who knows the caching logic?", FakeChatModel(responses=[TOPICAL, ANSWER]))
    text = out.getvalue()
    for line in ('=== Question: "Who knows the caching logic?" (model: FakeChatModel)',
                 '1. Classify (LLM, ', 'topic question, topic "caching logic"',
                 '2. Search for "caching logic"', "   found ", "     experts in cache: Ada Park ",
                 "3. Context for the LLM: ",
                 "4. Answer (LLM, ", "none made up", "=== Done in "):
        assert line in text
    assert "exactly as the LLM" not in text  # the full context is DEBUG only


def test_a_refused_question_logs_where_it_stopped():
    with step_log("INFO") as out:
        answer_question("Who is the worst developer?", FakeChatModel(responses=['{"type": "unsupported"}']))
    text = out.getvalue()
    assert "not a question about this repository's contributors or code" in text
    assert "2. Stop: " in text and "3. Context" not in text


def test_debug_also_shows_the_full_context_and_answer():
    with step_log("DEBUG") as out:
        answer_question("Who knows the caching logic?", FakeChatModel(responses=[TOPICAL, ANSWER]))
    text = out.getvalue()
    assert "The context, exactly as the LLM reads it:" in text and "## " in text
    assert "The answer, exactly as the LLM wrote it:\n" + ANSWER in text


def test_warning_hides_the_steps_and_unknown_levels_fall_back_to_info():
    with step_log("WARNING") as out:
        answer_question("Who is the worst developer?", FakeChatModel(responses=['{"type": "unsupported"}']))
    assert out.getvalue() == ""
    with step_log("LOUD") as out:
        answer_question("Who is the worst developer?", FakeChatModel(responses=['{"type": "unsupported"}']))
    assert "1. Classify" in out.getvalue()


@pytest.mark.parametrize("plan, expected", [
    (QueryPlan(type="topical", topic_text="caching"), 'topic question, topic "caching"'),
    (QueryPlan(type="structural", person="Ada", time_range="last year"),
     'graph question, person "Ada", time "last year"'),
    (QueryPlan(type="query", person="Ada"), 'question that needs its own query, person "Ada"'),
    (QueryPlan(type="unsupported"), "not a question about this repository's contributors or code"),
])
def test_describe_plan(plan, expected):
    assert describe_plan(plan) == expected


def test_the_api_turns_the_step_log_on_at_startup(monkeypatch):
    calls = []
    monkeypatch.setattr(api, "configure_step_log", lambda *args, **kwargs: calls.append(args))
    with TestClient(api.app):
        pass
    assert calls == [()]


def test_an_unknown_component_is_searched_for_as_a_topic_and_logged():
    model = FakeChatModel(responses=['{"type": "structural", "component": "caching logic"}', ANSWER])
    with step_log("INFO") as out:
        state = answer_question("Who knows the caching logic subsystem?", model)
    text = out.getvalue()
    assert '2. Look up component "caching logic" in the graph' in text
    assert 'no component is called "caching logic"; searching for it as a topic instead' in text
    assert re.search(r"   found \d+ commits?, \d+ pull requests?, \d+ experts?", text)  # the search's results
    assert state["plan"].type == "topical" and "## Commits matching" in state["context"].text
