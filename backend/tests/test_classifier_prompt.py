from collections import Counter

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.llm.prompts.user_query_classifier import CLASSIFIER_PROMPT, EXAMPLES
from app.llm.llm_output_schemas import QueryPlan


def _render(question="Who knows the caching logic?"):
    return CLASSIFIER_PROMPT.invoke({"question": question}).to_messages()


def test_only_variable_is_the_question():
    assert CLASSIFIER_PROMPT.input_variables == ["question"]


def test_structure_is_system_then_examples_then_question():
    messages = _render("Who touched the storage folder?")
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[-1], HumanMessage)
    assert messages[-1].content == "Who touched the storage folder?"
    pairs = messages[1:-1]
    assert len(pairs) == 2 * len(EXAMPLES)
    assert all(isinstance(m, HumanMessage) for m in pairs[0::2])
    assert all(isinstance(m, AIMessage) for m in pairs[1::2])


def test_question_with_braces_is_inserted_literally():
    assert _render("What does {this} mean?")[-1].content == "What does {this} mean?"


def test_every_type_has_at_least_three_examples():
    counts = Counter(plan.type for _, plan in EXAMPLES)
    assert all(counts[t] >= 3 for t in ("structural", "query", "topical", "unsupported"))


def test_example_answers_are_valid_query_plans():
    messages = _render()
    for (question, plan), human, ai in zip(EXAMPLES, messages[1:-1:2], messages[2:-1:2]):
        assert human.content == question
        assert QueryPlan.model_validate_json(ai.content) == plan


def test_examples_omit_empty_fields():
    ai = _render()[2]  # first example answer
    assert "null" not in ai.content


def test_component_versus_topic_boundary_is_taught():
    plans = dict(EXAMPLES)
    assert plans["Who is the expert on the cache component?"].type == "structural"
    assert plans["Who knows the caching logic?"].type == "topical"
    assert "caching logic" in _render()[0].content


def test_judging_people_is_unsupported():
    assert dict(EXAMPLES)["Who is the worst developer on the team?"].type == "unsupported"
    assert "Never judge or rank people" in _render()[0].content


def test_subsystems_modules_and_packages_are_components():
    plans = {question: plan.model_copy(update={"reason": None}) for question, plan in EXAMPLES}
    assert plans["Who knows the storage subsystem best?"] == QueryPlan(type="structural", component="storage")
    assert plans["Who maintains the api module?"] == QueryPlan(type="structural", component="api")
    system = _render()[0].content
    assert all(word in system for word in ("subsystem", "module", "package", "directory"))


def test_a_question_about_one_file_is_a_query():
    # A file is not a component: "the README" matches no folder, and a search by meaning can't
    # find who changed a file. A written query matches its path.
    plans = {question: plan for question, plan in EXAMPLES}
    plan = plans["Who has changed the README since June?"]
    assert (plan.type, plan.component, plan.time_range) == ("query", None, "since June")
    assert "A single file" in _render()[0].content


def test_lookup_versus_query_boundary_is_taught():
    plans = {question: plan.model_copy(update={"reason": None}) for question, plan in EXAMPLES}
    assert plans["What is @samlee an expert in?"].type == "structural"
    # Names a person but needs more than their profile, so it's a query, with the person kept.
    assert plans["If Ada left, which components would have no other expert?"] == QueryPlan(type="query", person="Ada")
    assert "Choose query even when the question names a person or component" in _render()[0].content
