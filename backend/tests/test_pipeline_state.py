from langgraph.graph import END, START, StateGraph

from app.llm.chain import PipelineState
from app.llm.llm_output_schemas import QueryPlan


def test_state_has_a_slot_for_every_step():
    assert set(PipelineState.__annotations__) == {
        "question", "history", "asked", "plan", "profile", "experts", "contributors",
        "pr_hits", "commit_hits", "issue_hits", "person_issues", "earlier_commit_hits", "period", "cypher", "tool_calls", "notes",
        "context", "answer",
    }


def test_langgraph_passes_our_models_through_unchanged():
    graph = StateGraph(PipelineState)
    graph.add_node("classify", lambda state: {"plan": QueryPlan(type="topical", topic_text=state["question"])})
    graph.add_edge(START, "classify")
    graph.add_edge("classify", END)

    final = graph.compile().invoke({"question": "caching logic"})
    assert final["question"] == "caching logic"
    assert final["plan"] == QueryPlan(type="topical", topic_text="caching logic")
    assert isinstance(final["plan"], QueryPlan)
