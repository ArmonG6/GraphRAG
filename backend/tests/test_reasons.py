"""Reasons: why the question was looked up the way it was, why each lookup was made, and why
the answer names each person. No extra LLM call: the classifier and the answer step write
them in the calls they already make, and the code writes each lookup's reason."""

import json
import logging

import pytest

from app.llm import chain
from app.llm.chain import answer_question, evidence_for
from app.llm.context_assembly import assemble_context
from app.llm.llm_provider import FakeChatModel
from app.llm.prompts.answer_generation import EXAMPLE_ANSWER, SYSTEM_PROMPT, generate_answer
from app.llm.prompts.user_query_classifier import EXAMPLES, classify_question
from app.llm.prompts.user_query_classifier import SYSTEM_PROMPT as CLASSIFIER_RULES
from retrieval.models import QueryError, QueryResult
from retrieval.traversal import get_experts_for_component
from retrieval.vector_search import search_commits_by_topic

TOPIC_PLAN = json.dumps({"reason": "Asks who knows a concept, so search for it by meaning.",
                         "type": "topical", "topic_text": "caching logic"})
NOTE = ("Ada Park [Contributor1] knows the caching logic best [Component1].\n\n"
        "Why these people:\n"
        "- Ada Park [Contributor1]: expertise score 0.92 on cache [Contributor1]; wrote the LRU cache commit [Commit1].")


def _run(question, *responses):
    llm = FakeChatModel(responses=list(responses))
    state = answer_question(question, llm)
    return evidence_for(state), state, llm


# --- The classifier's reason -----------------------------------------------------------------

def test_every_classifier_example_gives_a_one_sentence_reason():
    for question, plan in EXAMPLES:
        assert plan.reason and plan.reason.endswith(".") and plan.reason.count(". ") == 0, question


def test_reasons_describe_the_question_and_never_judge_people():
    judging = ("best developer", "skilled", "talented", "good at", "bad at", "better than", "weak", "strong")
    for _, plan in EXAMPLES:
        assert not any(word in plan.reason.lower() for word in judging), plan.reason
    assert "never judge people" in CLASSIFIER_RULES


def test_the_classifier_keeps_its_reason_trimmed():
    plan = classify_question("Who knows the caching logic?", FakeChatModel(responses=[
        '{"reason": "  Asks who knows a concept.  ", "type": "topical", "topic_text": "caching logic"}']))
    assert plan.reason == "Asks who knows a concept."


def test_the_step_log_shows_the_classifiers_reason(caplog):
    caplog.set_level(logging.INFO, logger="app")
    _run("Who knows the caching logic?", TOPIC_PLAN, NOTE)
    assert "   why: Asks who knows a concept, so search for it by meaning." in caplog.text


# --- Each lookup's reason -----------------------------------------------------------------------

def test_a_topic_questions_lookups_each_say_why():
    evidence, _, llm = _run("Who knows the caching logic?", TOPIC_PLAN, NOTE)
    assert evidence.route_reason == "Asks who knows a concept, so search for it by meaning."
    commits, prs, issues, *experts = evidence.tool_calls
    assert commits.reason == 'Find the commits whose summaries are closest in meaning to "caching logic".'
    assert prs.reason.startswith('Find pull requests about "caching logic"')
    assert issues.reason.startswith('Find Jira issues about "caching logic"')
    assert experts[0].reason == "The matches touched cache most, so find who knows it best."
    assert all("next most" in e.reason for e in experts[1:])
    assert len(llm.received) == 2  # classify and answer: the reasons cost no extra LLM call


def test_a_component_lookups_reasons_name_the_component():
    evidence, _, _ = _run("Who is the expert on the cache component?",
                          '{"reason": "Asks who knows a named component.", "type": "structural", "component": "cache"}',
                          "Ada Park [Contributor1] is the cache expert [Component1].")
    experts, contributors = evidence.tool_calls
    assert experts.reason == "The question asks about the cache component, so find who knows it best."
    assert contributors.reason == "Find everyone who has worked on cache, not only its experts."
    assert evidence.route_reason == "Asks who knows a named component."


def test_a_person_lookups_reason_names_the_person():
    evidence, _, _ = _run("What has Ada worked on?", '{"type": "structural", "person": "Ada"}',
                          "Ada Park [Contributor1] works on the cache [Component1].")
    profile, person_issues = evidence.tool_calls
    assert profile.reason == 'The question names "Ada", so find who that is and what they have worked on.'
    # The fake data has no Jira, so this finds nothing, but it is asked.
    assert person_issues.tool == "issues_for_person" and person_issues.result_count == 0


def test_an_unknown_component_says_why_it_was_searched_for_instead():
    evidence, _, _ = _run("Who knows the caching component?", '{"type": "structural", "component": "caching"}',
                          "Ada Park [Contributor1] knows it [Component1].")
    assert evidence.tool_calls[0].reason == 'No component is called "caching", so search commit summaries for it instead.'


def test_a_written_querys_attempts_each_say_why(monkeypatch):
    query = "MATCH (c:Component) RETURN c.name AS component"
    results = [QueryResult(ok=False, query=query, error=QueryError(kind="syntax", message="bad")),
               QueryResult(ok=True, query=query, columns=["component"], rows=[{"component": "cache"}])]
    monkeypatch.setattr(chain, "run_cypher", lambda query: results.pop(0))
    evidence, _, _ = _run("If Ada left, which components would have no other expert?",
                          '{"type": "query", "person": "Ada"}', json.dumps({"query": query}),
                          json.dumps({"query": query}), "One component [Row1].")
    profile, first, second = evidence.tool_calls
    assert profile.reason == 'Find who "Ada" is, so the query can match them exactly.'
    assert first.reason == "No fixed lookup can answer this, so run a read-only query written for the question."
    assert second.reason == "The first query failed (syntax), so run the corrected one."


def test_a_refused_question_keeps_the_classifiers_reason_and_no_people():
    evidence, _, _ = _run("What's the weather in Toronto?",
                          '{"reason": "Asks about the weather, not about this repository.", "type": "unsupported"}')
    assert evidence.route_reason == "Asks about the weather, not about this repository."
    assert evidence.tool_calls == [] and evidence.people == []


# --- "Why these people" ----------------------------------------------------------------------------

def _context():
    return assemble_context(topic="caching logic", experts=get_experts_for_component("cache"),
                            commit_hits=search_commits_by_topic("caching logic"))


def test_the_note_is_split_off_the_answer_with_each_person_tied_to_cited_facts():
    result = generate_answer("Who knows the caching logic?", _context(), FakeChatModel(responses=[NOTE]))
    assert result.text == "Ada Park [Contributor1] knows the caching logic best [Component1]."
    [ada] = result.people
    assert (ada.name, ada.contributor_id) == ("Ada Park", "c-ada")
    assert ada.reason == "expertise score 0.92 on cache [Contributor1]; wrote the LRU cache commit [Commit1]."
    assert "Commit1" in [c.label for c in result.citations]  # cited only in the note, still a citation
    assert result.grounded


def test_a_tag_the_note_makes_up_is_flagged():
    made_up = NOTE + "\n- Zed [Contributor9]: 40 commits [Commit9]."
    result = generate_answer("Who knows the caching logic?", _context(), FakeChatModel(responses=[made_up]))
    assert result.invalid_tags == ["Contributor9", "Commit9"] and not result.grounded
    assert result.people[-1].name == "Zed" and result.people[-1].contributor_id is None


def test_an_answer_without_a_note_has_no_people():
    result = generate_answer("Who knows the caching logic?", _context(),
                             FakeChatModel(responses=["No one stands out [Component1]."]))
    assert result.text == "No one stands out [Component1]." and result.people == []


@pytest.mark.parametrize("note", [
    "**Why these people:**\n* **Ada Park** [Contributor1] - 3 commits [Commit1].",
    "### Why these people\n1. Ada Park [Contributor1]: 3 commits [Commit1].",
    "Why these people: Ada Park [Contributor1]: 3 commits\nand the LRU cache [Commit1].",
])
def test_the_note_is_found_however_the_model_formats_it(note):
    result = generate_answer("Who knows the caching logic?", _context(),
                             FakeChatModel(responses=[f"Ada Park [Contributor1] knows it.\n\n{note}"]))
    assert result.text == "Ada Park [Contributor1] knows it."
    [ada] = result.people
    assert (ada.name, ada.contributor_id) == ("Ada Park", "c-ada") and "[Commit1]" in ada.reason


def test_the_answer_prompt_asks_for_the_note_and_shows_one():
    assert '"Why these people:"' in SYSTEM_PROMPT
    assert "describe activity, never skill or worth" in SYSTEM_PROMPT
    assert "Leave the note out when the answer names no one" in SYSTEM_PROMPT
    assert "\n\nWhy these people:\n- Ada Park [Contributor1]: " in EXAMPLE_ANSWER


def test_the_note_reaches_the_evidence_pack():
    evidence, state, _ = _run("Who knows the caching logic?", TOPIC_PLAN, NOTE)
    assert [p.contributor_id for p in evidence.people] == ["c-ada"]
    assert "Why these people" not in state["answer"].text
