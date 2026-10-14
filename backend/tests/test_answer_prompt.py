import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.llm.context_assembly import TAG_PATTERN
from app.llm.prompts.answer_generation import ANSWER_PROMPT, EXAMPLE_ANSWER, EXAMPLE_CONTEXT, SYSTEM_PROMPT


def _render(context="## Experts on [Component1] cache", question="Who knows cache?"):
    return ANSWER_PROMPT.invoke({"context": context, "question": question}).to_messages()


def _tags(text):
    return set(re.findall(rf"\[({TAG_PATTERN})\]", text))


def test_inputs_are_context_and_question():
    assert sorted(ANSWER_PROMPT.input_variables) == ["context", "question"]


def test_structure_is_system_example_then_real_question():
    system, example_q, example_a, real = _render()
    assert isinstance(system, SystemMessage)
    assert isinstance(example_q, HumanMessage) and isinstance(example_a, AIMessage)
    assert isinstance(real, HumanMessage)


def test_context_and_question_reach_the_final_message():
    real = _render("## Contributors to [Component3] storage", "Who maintains storage?")[-1]
    assert real.content == "Context:\n## Contributors to [Component3] storage\n\nQuestion: Who maintains storage?"


def test_braces_in_context_pass_through_literally():
    row = '- [Row1] {"name":"Ada Park","commits":3}'
    assert row in _render(context=row)[-1].content


def test_key_rules_are_present():
    for rule in ("Use only facts from the context", "cite the tag", "Never mention a person",
                 "say so plainly", "Never judge or rank", "Do not present bots as experts",
                 "Do not assume anyone's pronouns"):
        assert rule in SYSTEM_PROMPT


def test_worked_example_only_cites_tags_from_its_own_context():
    cited = _tags(EXAMPLE_ANSWER)
    assert cited  # the example must demonstrate citing
    assert cited <= _tags(EXAMPLE_CONTEXT)


def test_worked_example_uses_names_not_pronouns():
    assert not re.search(r"\b(he|she|him|her|his|hers)\b", EXAMPLE_ANSWER, re.IGNORECASE)
