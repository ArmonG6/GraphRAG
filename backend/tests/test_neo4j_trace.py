from app.llm import chain
from retrieval import neo4j_issues, neo4j_search, neo4j_traversal, traversal, vector_search


def test_trace_prints_each_stage_without_calling_an_llm(monkeypatch):
    monkeypatch.delenv("RETRIEVAL_BACKEND", raising=False)
    fake_hits = vector_search.search_commits_by_topic("caching")        # stub data, no database
    fake_expert = traversal.get_experts_for_component("cache")[0]
    monkeypatch.setenv("RETRIEVAL_BACKEND", "neo4j")
    monkeypatch.setattr(neo4j_search, "search_commits", lambda topic, **kwargs: fake_hits)
    monkeypatch.setattr(neo4j_search, "search_prs", lambda topic, **kwargs: [])
    monkeypatch.setattr(neo4j_issues, "search_issues", lambda topic, **kwargs: [])  # this graph has no Jira
    monkeypatch.setattr(neo4j_traversal, "get_experts_for_component",
                        lambda key, limit=5: [fake_expert] if key == fake_expert.component_key else [])

    lines = []
    context = chain.run_neo4j_trace("caching logic", out=lines.append)
    text = "\n".join(lines)

    assert '=== Topic search on the real graph: "caching logic"' in text
    assert f"Retrieved {len(fake_hits)} commits, 0 pull requests and 1 expert " in text
    assert f"  expert in cache: {fake_expert.contributor.display_name} ({fake_expert.score:.0%}" in text
    assert fake_hits[0].sha[:7] in text
    assert context.text in text                                           # the full LLM context is shown
    assert f"[Commit1] -> {fake_hits[0].sha}" in text                     # tags resolve to real IDs
    assert "--- Graph path for the explorer:" in text
    assert text.endswith("No answer yet: the answer step needs the real LLM, which is not connected.")


def test_main_without_flags_runs_the_fake_demo(monkeypatch):
    ran = []
    monkeypatch.setattr(chain, "run_demo", lambda: ran.append("demo"))
    assert chain.main([]) == 0 and ran == ["demo"]
