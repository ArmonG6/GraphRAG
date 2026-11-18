import re

import pytest

from app.llm.context_assembly import ALL_OMITTED, EMPTY_CONTEXT, TAG_PATTERN, assemble_context
from retrieval.models import QueryError, QueryResult
from retrieval.traversal import get_component_contributors, get_contributor_activity, get_experts_for_component
from retrieval.vector_search import search_commits_by_topic, search_prs_by_topic


def _caching_inputs():
    return dict(
        topic="caching logic",
        experts=get_experts_for_component("cache"),
        pr_hits=search_prs_by_topic("caching logic"),
        commit_hits=search_commits_by_topic("caching logic"),
    )


def _tags_in(text):
    return set(re.findall(rf"\[({TAG_PATTERN})\]", text))


def _everything():
    return dict(
        topic="cache",
        profile=get_contributor_activity("sam"),
        experts=get_experts_for_component("cache") + get_experts_for_component("api"),
        contributors=get_component_contributors("storage"),
        pr_hits=search_prs_by_topic("cache"),
        commit_hits=search_commits_by_topic("cache"),
        cypher=QueryResult(ok=True, query="MATCH ...", columns=["n"], rows=[{"n": i} for i in range(5)]),
    )


# --- Full context -------------------------------------------------------------------

def test_sections_appear_in_priority_order():
    text = assemble_context(**_everything()).text
    headers = [line for line in text.splitlines() if line.startswith("## ")]
    # Sam's profile is rendered first and lists api before cache, so api gets Component1.
    assert headers == [
        "## Contributor profile",
        "## Experts on [Component2] cache",
        "## Experts on [Component1] api",
        "## Contributors to [Component3] storage (1 contributor in total)",
        '## Pull requests matching "cache"',
        '## Commits matching "cache"',
        "## Query results",
    ]


def test_tags_in_text_and_lookup_table_match_exactly():
    ctx = assemble_context(**_everything())
    assert _tags_in(ctx.text) == set(ctx.citations)
    assert ctx.omitted == {}


def test_output_is_deterministic():
    assert assemble_context(**_caching_inputs()) == assemble_context(**_caching_inputs())


# --- Size limit -----------------------------------------------------------------------

@pytest.mark.parametrize("max_chars", [150, 300, 500, 800, 1200])
def test_text_never_exceeds_limit_and_tags_stay_consistent(max_chars):
    ctx = assemble_context(**_everything(), max_chars=max_chars)
    assert len(ctx.text) <= max_chars
    assert _tags_in(ctx.text) == set(ctx.citations)  # cut items left no tags behind


def test_cut_items_are_counted_and_noted():
    full = assemble_context(**_caching_inputs())
    ctx = assemble_context(**_caching_inputs(), max_chars=len(full.text) - 50)
    assert ctx.omitted == {"commits": 1}
    assert ctx.text.endswith("  (+1 more commit omitted to fit the size limit)")
    assert len(ctx.text) <= len(full.text) - 50


def test_higher_priority_sections_survive():
    ctx = assemble_context(**_caching_inputs(), max_chars=400)
    assert "## Experts on [Component1] cache" in ctx.text
    assert "[Commit" not in ctx.text
    assert ctx.omitted.get("commits") == 3


def test_fully_dropped_section_leaves_no_header_and_no_header_tags():
    # Experts fit; the storage contributors section is too big, so its component tag must vanish.
    experts = get_experts_for_component("cache")
    small = assemble_context(experts=experts)
    ctx = assemble_context(experts=experts, contributors=get_component_contributors("storage"),
                           max_chars=len(small.text) + 40)
    assert "Contributors to" not in ctx.text
    assert all(c.ref_id != "acme/shop:storage" for c in ctx.citations.values())
    assert ctx.omitted == {"contributors": 1}


def test_nothing_fits():
    ctx = assemble_context(**_caching_inputs(), max_chars=10)
    assert ctx.text == ALL_OMITTED
    assert ctx.citations == {}
    assert sum(ctx.omitted.values()) == 2 + 1 + 3  # experts + PR + commits


# --- Edge cases ---------------------------------------------------------------------

def test_empty_input():
    ctx = assemble_context()
    assert ctx.text == EMPTY_CONTEXT
    assert ctx.citations == {} and ctx.omitted == {}


def test_failed_query_is_reported_not_treated_as_data():
    failed = QueryResult(ok=False, query="MATC", error=QueryError(kind="syntax", message="Invalid input 'MATC'"))
    ctx = assemble_context(cypher=failed)
    assert ctx.text == ("## Query results\nFrom this query, written for the question:\n```cypher\nMATC\n```\n"
                        "Query failed (syntax): Invalid input 'MATC'")
    assert ctx.citations == {}


def test_query_with_no_rows():
    ctx = assemble_context(cypher=QueryResult(ok=True, query="MATCH ..."))
    assert "Query returned no rows." in ctx.text


def test_the_rows_come_with_the_query_that_produced_them():
    query = "MATCH (c:Component) WHERE NOT ()-[:EXPERT_IN]->(c)\nRETURN c.name AS component"
    ctx = assemble_context(cypher=QueryResult(ok=True, query=query, columns=["component"], rows=[{"component": "logger"}]))
    assert ctx.text == ("## Query results\nFrom this query, written for the question:\n"
                        f"```cypher\n{query}\n```\n"
                        '- [Row1] {"component":"logger"}')


def test_emails_in_the_query_are_hidden_like_everywhere_else():
    query = "MATCH (c:Commit) WHERE c.author_email = 'ada@example.com' RETURN count(c) AS commits"
    ctx = assemble_context(cypher=QueryResult(ok=True, query=query, columns=["commits"], rows=[{"commits": 3}]))
    assert "ada@example.com" not in ctx.text and "[email]" in ctx.text


def test_the_contributors_heading_gives_the_total_so_the_answer_never_counts():
    from retrieval.traversal import get_component_contributors

    rows = get_component_contributors("api")
    text = assemble_context(contributors=rows).text
    assert f"## Contributors to [Component1] api ({len(rows)} contributors in total)" in text


# --- A pull request and the commit it became ---------------------------------------------

def _pr_hit(number, **changes):
    from retrieval import stub_data
    from retrieval.models import PullRequestHit

    pr = next(p for p in stub_data.PULL_REQUESTS if p.number == number)
    return PullRequestHit(**(pr.model_dump() | changes), similarity=0.8)


def _commit_hit(prefix, **changes):
    from retrieval import stub_data
    from retrieval.models import CommitHit

    commit = next(c for c in stub_data.COMMITS if c.sha.startswith(prefix))
    return CommitHit(**(commit.model_dump() | changes), similarity=0.7)


def _commit_refs(ctx):
    return {c.ref_id[:7] for c in ctx.citations.values() if c.kind == "commit"}


def test_a_squash_merged_pull_request_carries_its_commit():
    # #15 has one commit, 41ee4b9, by the same person: the same change, so it is listed once, on
    # the pull request's line, where it can still be cited
    ctx = assemble_context(pr_hits=[_pr_hit(15)], commit_hits=[_commit_hit("41ee4b9"), _commit_hit("fc8091d")])
    assert " as [Commit1] 41ee4b9 (similarity" in ctx.text and ctx.text.count("41ee4b9") == 1
    assert _commit_refs(ctx) == {"41ee4b9", "fc8091d"}
    assert ctx.text.count("[Commit") == 2  # each commit once
    # the graph links the pull request to the commit it became
    assert any(e.type == "INCLUDES" and e.source == "acme/shop#15" and e.target.startswith("41ee4b9")
               for e in ctx.edges)


def test_a_pull_requests_commit_that_did_not_match_is_named_without_a_tag():
    ctx = assemble_context(pr_hits=[_pr_hit(15)])
    assert " as 41ee4b9 (similarity" in ctx.text and _commit_refs(ctx) == set()


def test_a_commit_by_someone_else_than_the_pull_requests_author_stays():
    other = _commit_hit("fc8091d").author
    ctx = assemble_context(pr_hits=[_pr_hit(15)], commit_hits=[_commit_hit("41ee4b9", author=other.model_dump())])
    assert _commit_refs(ctx) == {"41ee4b9"}


def test_a_merged_branchs_commits_stay_and_the_pull_request_counts_them():
    # #12 merged a branch of two commits; each is one part of the change, with its own files
    ctx = assemble_context(pr_hits=[_pr_hit(12)], commit_hits=[_commit_hit("fc8091d"), _commit_hit("270f7ff")])
    assert " with 2 commits (similarity" in ctx.text
    assert _commit_refs(ctx) == {"fc8091d", "270f7ff"}


def test_a_pull_request_that_was_not_merged_names_no_commit_and_hides_none():
    ctx = assemble_context(pr_hits=[_pr_hit(15, merged_at=None)])
    assert ", not merged (similarity" in ctx.text and "41ee4b9" not in ctx.text
    ctx = assemble_context(pr_hits=[_pr_hit(15, merged_at=None)], commit_hits=[_commit_hit("41ee4b9")])
    assert _commit_refs(ctx) == {"41ee4b9"}


def test_in_the_graph_a_commit_its_pull_request_carries_shows_its_hash():
    # a squash commit's message is its pull request's title: as labels, the two would read alike
    ctx = assemble_context(pr_hits=[_pr_hit(15)], commit_hits=[_commit_hit("41ee4b9"), _commit_hit("fc8091d")])
    labels = {n.id[:7]: n.label for n in ctx.nodes if n.kind == "commit"}
    assert labels["41ee4b9"] == "41ee4b9"
    assert labels["fc8091d"] != "fc8091d"  # a commit listed on its own keeps its message
    # the citation keeps the message, for the chip
    assert next(c.title for c in ctx.citations.values() if c.ref_id.startswith("41ee4b9")) != "41ee4b9"
