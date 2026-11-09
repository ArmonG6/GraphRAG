"""Follow-up questions rewritten to stand on their own, using the chat so far."""

import logging

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.llm.llm_provider import FakeChatModel
from app.llm.prompts.followup_rewriter import (
    EXAMPLES,
    MAX_TURN_CHARS,
    MAX_TURNS,
    StandaloneQuestion,
    Turn,
    build_messages,
    recent_turns,
    rewrite_followup,
    strip_tags,
)

HISTORY = [
    Turn("user", "Who is the expert on the cache component?"),
    Turn("assistant", "Ada Park [Contributor1] is the expert on the cache component [Component1] (score 0.92)."),
]
FOLLOW_UP = "What else have they worked on?"
REWRITTEN = "What else has Ada Park worked on besides the cache component?"


def _reply(question: str) -> str:
    return StandaloneQuestion(question=question).model_dump_json()


def test_a_follow_up_is_rewritten_from_the_conversation():
    llm = FakeChatModel(responses=[_reply(REWRITTEN)])
    assert rewrite_followup(FOLLOW_UP, HISTORY, llm) == REWRITTEN

    asked = llm.received[0][-1].content
    assert asked == (
        "Conversation so far:\n"
        "User: Who is the expert on the cache component?\n"
        "Assistant: Ada Park is the expert on the cache component (score 0.92).\n\n"
        f"New question: {FOLLOW_UP}"
    )


def test_the_first_question_of_a_chat_skips_the_llm():
    llm = FakeChatModel(responses=[])
    assert rewrite_followup("  Who knows the caching logic?  ", [], llm) == "Who knows the caching logic?"
    assert llm.received == []


def test_a_history_of_empty_messages_counts_as_no_history():
    llm = FakeChatModel(responses=[])
    assert rewrite_followup(FOLLOW_UP, [Turn("user", "  "), Turn("assistant", "[Row1]")], llm) == FOLLOW_UP
    assert llm.received == []


@pytest.mark.parametrize("reply", ["not json", '{"question": "   "}', '{"wrong": "field"}'])
def test_a_failed_or_empty_rewrite_keeps_the_question_as_asked(reply, caplog):
    with caplog.at_level(logging.WARNING):
        assert rewrite_followup(FOLLOW_UP, HISTORY, FakeChatModel(responses=[reply])) == FOLLOW_UP


def test_an_llm_error_is_logged_and_keeps_the_question(caplog):
    with caplog.at_level(logging.WARNING):
        assert rewrite_followup(FOLLOW_UP, HISTORY, FakeChatModel(responses=[])) == FOLLOW_UP  # the fake raises
    assert "Rewriting the follow-up failed" in caplog.text


def test_the_rewrite_is_trimmed():
    assert rewrite_followup(FOLLOW_UP, HISTORY, FakeChatModel(responses=[_reply(f"  {REWRITTEN}\n")])) == REWRITTEN


# --- What the LLM sees of the history ------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Ada Park [Contributor1] knows it.", "Ada Park knows it."),
    ("Ada Park [Contributor1, Commit2; File3] knows it.", "Ada Park knows it."),
    ("cache [Row1][Row2] and api [row3]", "cache and api"),
    ("Two experts: Ada [Contributor1] and Sam [PR12].", "Two experts: Ada and Sam."),
    ("dependabot[bot] opened it", "dependabot[bot] opened it"),            # not a tag
    ("see the [notes](https://example.com)", "see the [notes](https://example.com)"),
    ("[Unknown7] stays", "[Unknown7] stays"),                               # not one of our tag kinds
])
def test_tags_are_stripped_from_old_answers(text, expected):
    assert strip_tags(text) == expected


def test_only_the_last_turns_are_kept():
    history = [Turn("user" if i % 2 == 0 else "assistant", f"message {i}") for i in range(10)]
    assert [t.content for t in recent_turns(history)] == [f"message {i}" for i in range(10 - MAX_TURNS, 10)]


def test_a_long_answer_is_cut_to_its_start():
    long_answer = "Ada Park is the expert. " + "x" * 2000
    [turn] = recent_turns([Turn("assistant", long_answer)])
    assert turn.content.startswith("Ada Park is the expert.")
    assert len(turn.content) <= MAX_TURN_CHARS + 2 and turn.content.endswith(" …")


# --- The prompt ------------------------------------------------------------------------------

def test_structure_is_system_then_examples_then_the_conversation():
    messages = build_messages(FOLLOW_UP, recent_turns(HISTORY))
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[-1], HumanMessage) and messages[-1].content.endswith(f"New question: {FOLLOW_UP}")
    pairs = messages[1:-1]
    assert len(pairs) == 2 * len(EXAMPLES)
    assert all(isinstance(m, HumanMessage) for m in pairs[0::2])
    assert all(isinstance(m, AIMessage) for m in pairs[1::2])


def test_example_replies_are_valid_and_one_shows_a_question_kept_as_is():
    messages = build_messages(FOLLOW_UP, recent_turns(HISTORY))
    for (_, question, rewritten), human, ai in zip(EXAMPLES, messages[1:-1:2], messages[2:-1:2]):
        assert human.content.endswith(f"New question: {question}")
        assert StandaloneQuestion.model_validate_json(ai.content).question == rewritten
    assert any(question == rewritten for _, question, rewritten in EXAMPLES)


def test_examples_use_made_up_names_and_no_tags():
    text = " ".join([t.content for turns, _, _ in EXAMPLES for t in turns] + [q + " " + r for _, q, r in EXAMPLES])
    assert "[" not in text
    for real in ("Pres", "Mihaylov", "mehdy", "todocheck", "checker"):
        assert real not in text
