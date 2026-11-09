"""The prompt that has the LLM write a read-only Cypher query."""

import os
from datetime import date

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.llm.graph_schema import GRAPH_SCHEMA
from app.llm.llm_provider import FakeChatModel
from app.llm.prompts.cypher_writer import EXAMPLES, SYSTEM_PROMPT, build_messages, write_cypher
from retrieval.cypher_runner import check_read_only, run_cypher
from retrieval.models import QueryError, QueryResult

TODAY = date(2026, 11, 8)


def test_the_rules_include_the_graph_schema():
    assert GRAPH_SCHEMA in SYSTEM_PROMPT
    assert "CALL { ... }" in SYSTEM_PROMPT  # braces rendered once, not doubled
    assert "return an empty query instead of guessing" in SYSTEM_PROMPT


def test_the_rules_say_how_to_match_names_and_dates():
    assert "match it by the ID given (contributor_id or component_key), not by name" in SYSTEM_PROMPT
    assert "use datetime() - duration(...), not a written-out date" in SYSTEM_PROMPT


@pytest.mark.parametrize("question, query", EXAMPLES)
def test_examples_pass_the_read_only_check(question, query):
    assert check_read_only(query) is None


def test_examples_avoid_the_questions_we_check_the_route_with():
    asked = " ".join(q.lower() for q, _ in EXAMPLES)
    assert "only one person" not in asked and "reviewed the most" not in asked


def test_messages_are_rules_examples_then_the_question_with_the_date_repo_and_names():
    names = ["\"Ada\" in the question is Ada Park: match them by contributor_id 'c-ada'."]
    messages = build_messages("What does Ada review most?", today=TODAY, repo="acme/shop", names=names)
    assert isinstance(messages[0], SystemMessage)
    assert len(messages) == 1 + 2 * len(EXAMPLES) + 1
    assert isinstance(messages[-1], HumanMessage)
    assert messages[-1].content == ("What does Ada review most?\n\n"
                                    "(Today is 2026-11-08.\n"
                                    "The question is about the repository acme/shop.\n"
                                    "\"Ada\" in the question is Ada Park: match them by contributor_id 'c-ada'.)")


def test_a_failed_attempt_is_shown_so_the_llm_can_fix_it():
    failed = QueryResult(ok=False, query="MATCH (n) RETRUN n",
                         error=QueryError(kind="syntax", message="Invalid input 'RETRUN'"))
    messages = build_messages("How many commits?", today=TODAY, failed=failed)
    assert isinstance(messages[-2], AIMessage) and "MATCH (n) RETRUN n" in messages[-2].content
    assert messages[-1].content.startswith("That query failed (syntax): Invalid input 'RETRUN'")


def test_write_cypher_returns_the_query_trimmed():
    llm = FakeChatModel(responses=['{"query": "  MATCH (c:Commit) RETURN count(c) AS commits \\n"}'])
    assert write_cypher("How many commits?", llm, today=TODAY) == "MATCH (c:Commit) RETURN count(c) AS commits"


@pytest.mark.parametrize("reply", ['{"query": ""}', "not json", '{"cypher": "MATCH (n) RETURN n"}'])
def test_write_cypher_returns_none_when_there_is_no_query(reply):
    assert write_cypher("How many commits?", FakeChatModel(responses=[reply]), today=TODAY) is None


@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and expertise scores; set RUN_NEO4J_TESTS=1")
@pytest.mark.parametrize("question, query", EXAMPLES)
def test_examples_run_on_the_real_graph(local_env, question, query):
    from retrieval.backend import get_graph_driver

    result = run_cypher(query, driver=get_graph_driver())
    assert result.ok, result.error
