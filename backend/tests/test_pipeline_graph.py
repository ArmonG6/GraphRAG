import pytest

from app.llm.chain import UNSUPPORTED_ANSWER, build_pipeline, route_after_classify
from app.llm.llm_provider import FakeChatModel
from app.llm.llm_output_schemas import QueryPlan


def _run(question, plan_json, answer=None):
    responses = [plan_json] + ([answer] if answer is not None else [])
    llm = FakeChatModel(responses=responses)
    final = build_pipeline(llm).invoke({"question": question})
    return final, llm


# --- Routing --------------------------------------------------------------------------

@pytest.mark.parametrize("plan, node", [
    (QueryPlan(type="topical", topic_text="caching"), "retrieve_topical"),
    (QueryPlan(type="structural", person="Ada"), "retrieve_structural"),
    (QueryPlan(type="structural", component="cache"), "retrieve_structural"),
    (QueryPlan(type="structural"), "retrieve_by_query"),
    (QueryPlan(type="structural", time_range="last year"), "retrieve_by_query"),
    (QueryPlan(type="query"), "retrieve_by_query"),
    (QueryPlan(type="query", person="Ada", component="cache"), "retrieve_by_query"),
    (QueryPlan(type="unsupported"), "unsupported"),
])
def test_route_after_classify(plan, node):
    assert route_after_classify({"plan": plan}) == node


def test_graph_has_the_planned_nodes():
    graph = build_pipeline(FakeChatModel()).get_graph()
    assert set(graph.nodes) == {"__start__", "understand", "classify", "retrieve_topical", "retrieve_structural",
                                "retrieve_by_query", "assemble", "generate", "unsupported", "query_failed",
                                "__end__"}


# --- End to end on each route ----------------------------------------------------------

def test_topical_question_end_to_end():
    final, llm = _run(
        "Who knows the caching logic?",
        '{"type": "topical", "topic_text": "caching logic"}',
        "Ada Park [Contributor1] knows the caching logic best [Component1]; Sam Lee [Contributor2] reviewed it [PR1].",
    )
    assert final["plan"].type == "topical"
    assert final["commit_hits"] and final["pr_hits"] and final["experts"]
    assert '## Commits matching "caching logic"' in final["context"].text
    answer = final["answer"]
    assert answer.grounded
    assert [c.ref_id for c in answer.citations] == ["c-ada", "acme/shop:cache", "c-sam", "acme/shop#12"]
    assert any(n.kind == "topic" for n in answer.nodes) and answer.edges
    assert len(llm.received) == 2  # classify + generate


def test_structural_question_end_to_end():
    final, llm = _run(
        "Who is the expert on the cache component?",
        '{"type": "structural", "component": "cache"}',
        "Ada Park [Contributor1] has the highest expertise score on the cache component [Component1].",
    )
    assert "## Experts on [Component1] cache" in final["context"].text
    assert "## Contributors to [Component1] cache" in final["context"].text
    assert final["answer"].grounded
    assert all(n.kind != "topic" for n in final["answer"].nodes)  # no topic search on this route
    assert len(llm.received) == 2


def test_unsupported_questions_skip_retrieval_and_answer_llm():
    final, llm = _run("Who is the worst developer on the team?", '{"type": "unsupported"}')
    assert final["answer"].text == UNSUPPORTED_ANSWER
    assert not final["answer"].grounded
    assert "context" not in final and "experts" not in final
    assert len(llm.received) == 1  # classify only


def test_classifier_failure_ends_as_unsupported():
    final, llm = _run("Who knows caching?", "not json at all")
    assert final["answer"].text == UNSUPPORTED_ANSWER
    assert len(llm.received) == 1


def test_time_range_note_reaches_the_answer_llm():
    final, llm = _run(
        "What has Ada worked on in the last 3 months?",
        '{"type": "structural", "person": "Ada", "time_range": "last 3 months"}',
        "Ada Park [Contributor1] worked on the cache.",
    )
    sent_to_answer_llm = llm.received[1][-1].content
    assert 'The time limit "last 3 months" could not be applied' in sent_to_answer_llm
    assert final["answer"].grounded


def test_nothing_found_never_calls_the_answer_llm():
    final, llm = _run("Who knows kubernetes helm charts?", '{"type": "topical", "topic_text": "kubernetes helm charts"}')
    assert final["answer"].text.startswith("I couldn't find anything")
    assert len(llm.received) == 1
