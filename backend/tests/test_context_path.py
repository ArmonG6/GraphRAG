from app.llm.context_assembly import assemble_context
from retrieval.stub_data import _sha
from retrieval.traversal import get_component_contributors, get_contributor_activity, get_experts_for_component
from retrieval.vector_search import search_commits_by_topic, search_prs_by_topic

CACHE, API = "acme/shop:cache", "acme/shop:api"
TOPIC = "topic:caching logic"


def _caching(**overrides):
    return assemble_context(**{
        "topic": "caching logic",
        "experts": get_experts_for_component("cache"),
        "pr_hits": search_prs_by_topic("caching logic"),
        "commit_hits": search_commits_by_topic("caching logic"),
    } | overrides)


def _edges(ctx):
    return {(e.source, e.type, e.target) for e in ctx.edges}


def test_caching_example_produces_expected_edges():
    lru, ttl, inval = _sha("ada-lru"), _sha("ada-ttl"), _sha("ada-invalidate")
    pr = "acme/shop#12"
    assert _edges(_caching()) == {
        ("c-ada", "EXPERT_IN", CACHE), ("c-sam", "EXPERT_IN", CACHE),
        (TOPIC, "MATCHED", pr), ("c-ada", "OPENED", pr), ("c-sam", "REVIEWED", pr),
        (pr, "INCLUDES", lru), (pr, "INCLUDES", ttl), (pr, "TOUCHES", CACHE),
        (TOPIC, "MATCHED", lru), (TOPIC, "MATCHED", ttl), (TOPIC, "MATCHED", inval),
        ("c-ada", "AUTHORED", lru), ("c-ada", "AUTHORED", ttl), ("c-ada", "AUTHORED", inval),
        (lru, "TOUCHES", CACHE), (ttl, "TOUCHES", CACHE), (inval, "TOUCHES", CACHE), (inval, "TOUCHES", API),
        (lru, "MODIFIES", "acme/shop:cache/lru.py"), (lru, "MODIFIES", "acme/shop:cache/__init__.py"),
        (ttl, "MODIFIES", "acme/shop:cache/lru.py"), (ttl, "MODIFIES", "acme/shop:cache/ttl.py"),
        (inval, "MODIFIES", "acme/shop:cache/invalidation.py"), (inval, "MODIFIES", "acme/shop:api/products.py"),
    }


def test_edge_properties():
    edges = {(e.source, e.type, e.target): e.properties for e in _caching().edges}
    assert edges[("c-sam", "REVIEWED", "acme/shop#12")] == {"states": ["CHANGES_REQUESTED", "APPROVED"]}
    assert edges[("c-ada", "EXPERT_IN", CACHE)] == {"score": 0.92, "commit_count": 3, "review_count": 0}
    assert edges[(TOPIC, "MATCHED", "acme/shop#12")]["similarity"] == 1.0


def test_every_edge_connects_existing_nodes_and_nodes_are_unique():
    ctx = assemble_context(
        topic="cache", profile=get_contributor_activity("sam"), experts=get_experts_for_component("cache"),
        contributors=get_component_contributors("api"), pr_hits=search_prs_by_topic("cache"),
        commit_hits=search_commits_by_topic("cache"),
    )
    ids = [n.id for n in ctx.nodes]
    assert len(ids) == len(set(ids))
    assert all(e.source in ids and e.target in ids for e in ctx.edges)
    keys = [(e.source, e.type, e.target) for e in ctx.edges]
    assert len(keys) == len(set(keys))


def test_nodes_are_cited_entities_or_the_topic():
    ctx = _caching()
    cited = {c.ref_id for c in ctx.citations.values()}
    assert {n.id for n in ctx.nodes} == cited | {TOPIC}
    ada = next(n for n in ctx.nodes if n.id == "c-ada")
    assert (ada.kind, ada.label) == ("contributor", "Ada Park")


def test_cut_items_do_not_appear_in_path():
    ctx = _caching(max_chars=700)  # commits are cut
    assert ctx.omitted == {"commits": 3}
    assert all(n.kind != "commit" and n.kind != "file" for n in ctx.nodes)
    assert all(e.type not in ("AUTHORED", "INCLUDES", "MODIFIES") for e in ctx.edges)


def test_cut_row_adds_no_edge_even_if_both_ends_are_visible_elsewhere():
    # Ada's profile tags Ada and cache; the contributors section for cache is then cut.
    # A CONTRIBUTED_TO edge would claim a fact the LLM never saw.
    profile_only = assemble_context(profile=get_contributor_activity("ada"))
    ctx = assemble_context(profile=get_contributor_activity("ada"), contributors=get_component_contributors("cache"),
                           max_chars=len(profile_only.text) + 30)
    assert ctx.omitted == {"contributors": 2}
    assert ("c-ada", "EXPERT_IN", CACHE) in _edges(ctx)  # from the profile, which was shown
    assert all(e.type != "CONTRIBUTED_TO" for e in ctx.edges)


def test_no_topic_node_without_topic_matches():
    ctx = assemble_context(experts=get_experts_for_component("cache"))
    assert all(n.kind != "topic" for n in ctx.nodes)
    assert _edges(ctx) == {("c-ada", "EXPERT_IN", CACHE), ("c-sam", "EXPERT_IN", CACHE)}


def test_empty_context_has_empty_path():
    ctx = assemble_context()
    assert ctx.nodes == [] and ctx.edges == []


def test_an_expert_gets_one_link_to_the_component_not_two():
    ctx = assemble_context(experts=get_experts_for_component("cache"), contributors=get_component_contributors("cache"))
    edges = _edges(ctx)
    experts = {r.contributor.contributor_id for r in get_experts_for_component("cache")}
    for person in experts:
        assert (person, "EXPERT_IN", CACHE) in edges
        assert (person, "CONTRIBUTED_TO", CACHE) not in edges  # would be drawn on top of the expert link
    others = {r.contributor.contributor_id for r in get_component_contributors("cache")} - experts
    assert all((person, "CONTRIBUTED_TO", CACHE) in edges for person in others)
