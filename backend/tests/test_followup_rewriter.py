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
        reply = StandaloneQuestion.model_validate_json(ai.content)
        assert reply.question == rewritten
        assert reply.points_back == (question != rewritten)  # a question kept as asked points back to nothing
    assert any(question == rewritten for _, question, rewritten in EXAMPLES)


def test_a_question_that_points_back_to_nothing_is_kept_whatever_the_rewrite():
    # the model judged it a new subject but "helped" anyway: the code keeps the question as asked
    added = StandaloneQuestion(points_back=False, question="Who reviewed the GitLab work on Jira in 2022?")
    llm = FakeChatModel(responses=[added.model_dump_json()])
    assert rewrite_followup("Who reviewed the Gitlab work?", HISTORY, llm) == "Who reviewed the Gitlab work?"


def test_points_back_is_decided_before_the_rewrite():
    assert list(StandaloneQuestion.model_fields) == ["points_back", "question"]


def test_examples_use_made_up_names_and_no_tags():
    text = " ".join([t.content for turns, _, _ in EXAMPLES for t in turns] + [q + " " + r for _, q, r in EXAMPLES])
    assert "[" not in text
    for real in ("Pres", "Mihaylov", "mehdy", "todocheck", "checker", "Jira", "GitLab"):
        assert real not in text


def test_a_question_naming_its_own_subject_is_kept_even_after_a_time_limited_one():
    from app.llm.prompts.followup_rewriter import SYSTEM_PROMPT

    assert "never add a topic, person or time limit the new question doesn't point back to" in SYSTEM_PROMPT
    # an example where an earlier question had a time limit and the new one is kept as asked
    assert any(question == rewritten and any("2022" in t.content for t in turns)
               for turns, question, rewritten in EXAMPLES)


def test_a_them_the_question_names_itself_does_not_point_back():
    """In a real chat, "...and who opened them?" gained the earlier topic and year: "them" read
    as pointing back, though it meant the pull requests the question had just named."""
    from app.llm.prompts.followup_rewriter import SYSTEM_PROMPT

    assert '"them" is those pull requests, not anything in the conversation' in SYSTEM_PROMPT
    assert "does not point back" in StandaloneQuestion.model_fields["points_back"].description
    kept = [question for turns, question, rewritten in EXAMPLES if question == rewritten]
    assert "How many pull requests were merged, and who opened them?" in kept


# --- Optional: the real LLM (tiny OpenRouter cost) -----------------------------------------

LIVE_HISTORY = [  # from a real chat, the answers shortened
    Turn("user", "who knpws Jira Authentication?"),
    Turn("assistant", "Pres Mihaylov knows Jira authentication best: Pres authored most of the matching changes. "
                      "mehdy reviewed the API token authentication pull request, and Jasper-Ben approved the pre-v9 "
                      "JIRA server pull request and fixed the Jira URL validation regexes in a 2022 commit."),
    Turn("user", "Who worked on Jira Authentication in 2022?"),
    Turn("assistant", "In 2022, Pres Mihaylov authored all three matching pull requests: adding support for Jira "
                      "servers prior to v9, adding the Jira API token to the CI test environment, and implementing "
                      "API token authentication for the Jira issue tracker. Jasper-Ben approved the pull request for "
                      "pre-v9 Jira server support and made a commit fixing URL validation regexes for Jira, GitLab, "
                      "and Redmine issue trackers. mehdy reviewed the API token authentication pull request."),
]


@pytest.mark.skipif(__import__("os").environ.get("RUN_LIVE_TESTS") != "1",
                    reason="calls the real LLM; set RUN_LIVE_TESTS=1")
@pytest.mark.parametrize("question, check", [
    # mentioned in passing in the answer, but a new subject: kept as asked (it once gained
    # "related to Jira Authentication in 2022")
    ("Who reviewed the Gitlab issue tracker work?",
     lambda rewritten: "jira" not in rewritten.lower() and "2022" not in rewritten),
    # real follow-ups still get their topic and person
    ("What about in 2021?", lambda rewritten: "jira" in rewritten.lower() and "2021" in rewritten),
    ("and who reviewed his commits?", lambda rewritten: "Pres Mihaylov" in rewritten),
])
def test_live_rewrite_keeps_new_subjects_and_fills_in_follow_ups(local_env, question, check):
    from app.llm.llm_provider import get_chat_model

    rewritten = rewrite_followup(question, LIVE_HISTORY, get_chat_model())
    assert check(rewritten), rewritten


THEM_HISTORY = [  # a real chat, shortened: before the fix, about half of rewrites added its topic and year
    Turn("user", "Who knows Jira authentication?"),
    Turn("assistant", "Pres Mihaylov has the most work on Jira authentication: API token authentication #174 and "
                      "support for Jira servers older than v9 #198. Other people also worked on this: Jasper-Ben, "
                      "mehdy, Emoto13."),
    Turn("user", "Who worked on Jira authentication in 2022? then What about in 2021?"),
    Turn("assistant", "In 2021, three people show up in the matching work on Jira authentication.\n\nPres Mihaylov "
                      "opened the pull request that moved the authentication middleware into each issue tracker's "
                      "implementation, merged on 9 January 2021 #128. mehdy reviewed that pull request and approved "
                      "it #128. Emoto13 made a commit on 22 June 2021 that adds YouTrack as a supported issue "
                      "tracker."),
]


@pytest.mark.skipif(__import__("os").environ.get("RUN_LIVE_TESTS") != "1",
                    reason="calls the real LLM; set RUN_LIVE_TESTS=1")
def test_live_a_them_the_question_names_is_kept_as_asked(local_env):
    from app.llm.llm_provider import get_chat_model

    question = "How many bugfix pull requests were merged, and who opened them?"
    assert rewrite_followup(question, THEM_HISTORY, get_chat_model()) == question
