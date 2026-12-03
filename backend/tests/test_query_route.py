"""Questions that need their own query: the LLM writes Cypher, run_cypher runs it.

The LLM is scripted (FakeChatModel) and Neo4j is replaced by a scripted runner, so these
check the route's logic: success, a fixed retry, giving up, empty results, and that a
query that writes never reaches the database.
"""

import logging
from datetime import date

import pytest

from app.llm import chain
from app.llm.chain import QUERY_FAILED_ANSWER, answer_question
from app.llm.llm_provider import FakeChatModel
from app.llm.prompts.cypher_writer import CypherQuery
from retrieval import cypher_runner
from retrieval.models import QueryError, QueryResult
from retrieval.scope import Scope

QUESTION = "Which components does only one person understand?"
PLAN = '{"type": "query"}'
QUERY = "MATCH (p:Contributor)-[:EXPERT_IN]->(c:Component) WITH c, collect(p.name) AS experts WHERE size(experts) = 1 RETURN c.name AS component, experts[0] AS expert"
FIXED_QUERY = QUERY + " ORDER BY component"
ROWS = [{"component": "checker", "expert": "Pres Mihaylov"}, {"component": "fetcher", "expert": "Pres Mihaylov"}]
ANSWER = "Two components have a single expert, Pres Mihaylov: checker [Row1] and fetcher [Row2]."


def _query(q: str) -> str:
    """The query-writing LLM's reply."""
    return CypherQuery(query=q).model_dump_json()


def ok(rows=ROWS) -> QueryResult:
    return QueryResult(ok=True, query=QUERY, columns=["component", "expert"], rows=rows)


def failure(kind="syntax", message="Invalid input 'RETRUN'", query=QUERY) -> QueryResult:
    return QueryResult(ok=False, query=query, error=QueryError(kind=kind, message=message))


@pytest.fixture
def runner(monkeypatch):
    """Replaces Neo4j: returns the scripted results in order and records each query it got."""

    class Runner:
        def __init__(self):
            self.results: list[QueryResult] = []
            self.queries: list[str] = []
            self.params: list[dict | None] = []

        def __call__(self, query: str, params: dict | None = None) -> QueryResult:
            self.queries.append(query)
            self.params.append(params)
            return self.results.pop(0)

    fake = Runner()
    monkeypatch.setattr(chain, "run_cypher", fake)
    return fake


def test_the_rows_are_answered_with_row_tags(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), ANSWER])
    state = answer_question(QUESTION, llm)

    assert runner.queries == [QUERY]
    assert "## Query results" in state["context"].text and "[Row1]" in state["context"].text
    answer = state["answer"]
    assert answer.text == ANSWER and answer.grounded
    assert [c.kind for c in answer.citations] == ["row", "row"]
    assert len(llm.received) == 3  # classify, write the query, answer


def test_the_query_prompt_has_the_schema_the_question_and_todays_date(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), ANSWER])
    answer_question(QUESTION, llm)

    prompt = llm.received[1]
    assert "(Contributor)-[:EXPERT_IN" in prompt[0].content
    assert QUESTION in prompt[-1].content
    assert f"Today is {date.today().isoformat()}." in prompt[-1].content


PROJECT = Scope(repos=("acme/shop", "acme/billing"), jira_projects=("acme.atlassian.net/SCRUM",))


def test_a_project_reaches_the_query_as_parameters_and_in_the_prompt(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(SCOPED_QUERY), ANSWER])
    answer_question(QUESTION, llm, scope=PROJECT)

    assert runner.params == [{"repos": ["acme/shop", "acme/billing"],
                              "jira_projects": ["acme.atlassian.net/SCRUM"]}]
    asked = llm.received[1][-1].content
    assert "$repos holds the repositories acme/shop, acme/billing" in asked
    assert "r.full_name IN $repos" in asked and "k.repo IN $repos" in asked
    assert "$jira_projects holds the Jira projects acme.atlassian.net/SCRUM" in asked
    assert "write $repos and $jira_projects themselves in the query, never the names" in asked
    assert "never with the Contributor totals" in asked  # they count every repository


def test_a_project_without_jira_tells_the_query_to_leave_jira_alone(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(SCOPED_QUERY), ANSWER])
    answer_question(QUESTION, llm, scope=Scope(repos=("acme/shop",)))

    asked = llm.received[1][-1].content
    assert "$jira_projects is empty: match no Jira nodes." in asked
    # the project's own rule replaces the one-line repository hint
    assert "The question is about the repository" not in asked


SCOPED_QUERY = QUERY.replace("WITH c,", "WHERE c.repo IN $repos WITH c,")


def test_a_query_that_ignores_the_project_never_runs_and_is_retried(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), _query(SCOPED_QUERY), ANSWER])
    state = answer_question(QUESTION, llm, scope=PROJECT)

    assert runner.queries == [SCOPED_QUERY]  # the first one never reached the database
    retry = llm.received[2][-1].content
    assert "That query failed (scope): The question is limited to the project's repositories" in retry
    refused = state["tool_calls"][0]
    assert refused.error.startswith("scope: The question is limited")  # shown in the evidence
    assert "stay inside the chosen project" in refused.reason
    assert state["answer"].grounded


def test_two_queries_outside_the_project_end_with_the_scope_reply_and_nothing_run(runner):
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), _query(QUERY)])
    state = answer_question(QUESTION, llm, scope=PROJECT)

    assert runner.queries == []
    assert state["answer"].text == chain.SCOPE_FAILED_ANSWER
    assert not state["answer"].grounded


def test_a_query_that_names_the_projects_repository_runs(runner):
    # The LLM sometimes writes the names in instead of $repos; that keeps to them just the same.
    named = QUERY.replace("WITH c,", "WHERE c.repo = 'acme/shop' WITH c,")
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(named), ANSWER])
    answer_question(QUESTION, llm, scope=PROJECT)

    assert runner.queries == [named]


def test_without_a_project_the_query_runs_as_before(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), ANSWER])
    answer_question(QUESTION, llm)

    assert runner.params == [None]
    assert "$repos" not in llm.received[1][-1].content


def test_a_failed_query_is_fixed_on_the_second_try(runner):
    runner.results = [failure(), ok()]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), _query(FIXED_QUERY), ANSWER])
    state = answer_question(QUESTION, llm)

    assert runner.queries == [QUERY, FIXED_QUERY]
    retry_prompt = llm.received[2]
    assert QUERY in retry_prompt[-2].content  # the failed query, as the LLM's earlier reply
    assert "That query failed (syntax): Invalid input 'RETRUN'" in retry_prompt[-1].content
    assert state["answer"].grounded


def test_two_failures_end_with_the_standard_reply_and_no_answer_llm(runner):
    runner.results = [failure(), failure()]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), _query(QUERY)])
    state = answer_question(QUESTION, llm)

    assert state["answer"].text == QUERY_FAILED_ANSWER
    assert not state["answer"].grounded
    assert len(runner.queries) == 2 and len(llm.received) == 3


@pytest.mark.parametrize("kind", ["connection", "internal"])
def test_failures_the_llm_cant_fix_are_not_retried(runner, kind):
    runner.results = [failure(kind=kind, message="Neo4j is unreachable")]
    llm = FakeChatModel(responses=[PLAN, _query(QUERY)])
    state = answer_question(QUESTION, llm)

    assert state["answer"].text == QUERY_FAILED_ANSWER
    assert len(runner.queries) == 1 and len(llm.received) == 2


def test_a_query_that_writes_never_reaches_the_database(monkeypatch):
    class NoDatabase:
        def session(self, **kwargs):
            raise AssertionError("a query that writes must be rejected before it reaches Neo4j")

    monkeypatch.setattr(chain, "run_cypher", lambda query: cypher_runner.run_cypher(query, driver=NoDatabase()))
    llm = FakeChatModel(responses=[PLAN, _query("MATCH (n) DETACH DELETE n"), _query("MATCH (c:Component) SET c.name = 'x'")])
    state = answer_question(QUESTION, llm)

    assert state["answer"].text == QUERY_FAILED_ANSWER
    assert "That query failed (rejected): Query is read-only; 'DETACH' is not allowed." in llm.received[2][-1].content


def test_no_rows_is_an_answer_the_llm_explains(runner, caplog):
    # "No component has exactly one expert" is an answer, not "I couldn't find anything".
    caplog.set_level(logging.INFO, logger="app")
    runner.results = [ok(rows=[])]
    explained = "The query looked for components with exactly one expert, and found none."
    llm = FakeChatModel(responses=[PLAN, _query(QUERY), explained])
    state = answer_question(QUESTION, llm)

    assert state["answer"].text == explained
    assert "Query returned no rows." in llm.received[2][-1].content  # with the query above it
    assert QUERY in llm.received[2][-1].content
    assert "the query found no rows, so the answer says what it looked for" in caplog.text


@pytest.mark.parametrize("reply", ['{"query": "   "}', "not json"])
def test_no_query_from_the_llm_runs_nothing(runner, reply):
    llm = FakeChatModel(responses=[PLAN, reply])
    state = answer_question(QUESTION, llm)

    assert state["answer"].text == QUERY_FAILED_ANSWER
    assert runner.queries == []


def test_the_step_log_shows_the_query_the_failure_and_the_rows(runner, caplog):
    caplog.set_level(logging.INFO, logger="app")
    runner.results = [failure(), ok()]
    answer_question(QUESTION, FakeChatModel(responses=[PLAN, _query(QUERY), _query(FIXED_QUERY), ANSWER]))
    text = caplog.text

    for line in ("2. Write a graph query for the question", "   query (LLM, ", f"     {QUERY}",
                 "   failed (syntax, ", "Invalid input 'RETRUN'", "   asking the LLM to fix it",
                 "   found 2 rows", "3. Context for the LLM: "):
        assert line in text


# --- Names the question gives ------------------------------------------------------------

def test_named_people_and_components_reach_the_writer_as_graph_ids(runner):
    runner.results = [ok()]
    plan = '{"type": "query", "person": "Ada", "component": "cache"}'
    llm = FakeChatModel(responses=[plan, _query(QUERY), ANSWER])
    answer_question("If Ada left, would anyone else know the cache component?", llm)

    told = llm.received[1][-1].content
    assert "\"Ada\" in the question is Ada Park: match them by contributor_id 'c-ada'." in told
    assert "\"cache\" in the question is the component with component_key 'acme/shop:cache'." in told


def test_the_answer_step_gets_todays_date_and_the_names_too(runner):
    # The answer reads the query, which matches IDs and may use dates: without these notes it
    # can't tell that 'c-ada' is Ada, or that a date in the query is today.
    runner.results = [ok()]
    llm = FakeChatModel(responses=['{"type": "query", "person": "Ada"}', _query(QUERY), ANSWER])
    state = answer_question("If Ada left, which components would have no other expert?", llm)

    notes = state["context"].text.split("\n\n")[0]
    assert notes.startswith("## Notes")
    assert f"Today is {date.today().isoformat()}." in notes
    assert "\"Ada\" in the question is Ada Park" in notes


def test_an_ambiguous_name_lists_the_other_people_it_fits(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=['{"type": "query", "person": "Sam"}', _query(QUERY), ANSWER])
    answer_question("Who does Sam review with most?", llm)

    told = llm.received[1][-1].content
    assert "\"Sam\" in the question is Sam Lee: match them by contributor_id 'c-sam'." in told
    assert "\"Sam\" also fits Samantha Ortiz ('c-samantha'), less closely." in told


def test_names_that_match_nothing_are_said_so(runner):
    runner.results = [ok()]
    llm = FakeChatModel(responses=['{"type": "query", "person": "Zed", "component": "billing"}', _query(QUERY), ANSWER])
    answer_question("If Zed left, who would know billing?", llm)

    told = llm.received[1][-1].content
    assert 'No one in the graph matches "Zed".' in told
    assert 'No component is called "billing".' in told
