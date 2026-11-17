"""End-to-end check of the whole question-answering pipeline on the real graph.

Opt-in: needs the local Neo4j loaded with todocheck (with embeddings and the vector index)
and OpenRouter for embedding the topic (a tiny cost). The two LLM replies are scripted with
FakeChatModel, so this checks everything around the LLM with real data: the classify ->
retrieve -> assemble -> generate wiring, real IDs flowing into citations, and the graph path.
"""

import os
import re

import pytest

from app.llm.chain import answer_question
from app.llm.context_assembly import without_repeats
from app.llm.llm_provider import FakeChatModel

QUESTION = "Who worked on Jira API token authentication?"
TOPIC = "Jira API token authentication"

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_NEO4J_TESTS") != "1" or os.environ.get("RUN_LIVE_TESTS") != "1",
    reason="needs Neo4j with todocheck data and OpenRouter; set RUN_NEO4J_TESTS=1 and RUN_LIVE_TESTS=1",
)


@pytest.fixture
def real_graph(local_env, monkeypatch):
    monkeypatch.setenv("RETRIEVAL_BACKEND", "neo4j")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openrouter")


def test_topical_question_is_answered_from_the_real_graph(real_graph):
    llm = FakeChatModel(responses=[
        f'{{"type": "topical", "topic_text": "{TOPIC}"}}',
        "[Contributor1] worked on this: [Commit1] added API token authentication for the Jira issue tracker.",
    ])
    state = answer_question(QUESTION, llm)

    # Retrieval found real todocheck commits, the Jira API token one among the top hits
    hits = state["commit_hits"]
    assert hits and all(h.repo == "presmihaylov/todocheck" for h in hits)
    assert any("apitoken" in h.message for h in hits[:3])
    # ...and the Jira API token pull request, reviewed by mehdy (not by its author's own replies)
    jira = next(pr for pr in state["pr_hits"] if pr.number == 174)
    assert {r.github_login for r in jira.reviewers} == {"mehdy"}
    # Experts come from the components the hits touched most, never the root or test folders here
    experts = state["experts"]
    assert experts and experts[0].contributor.github_login == "presmihaylov"
    assert {e.component_key.split(":")[1] for e in experts} <= {"authmanager", "config", "issuetracker"}

    # The top commit is #174's squash commit, the same change, so it is listed once, tagged on
    # #174's line ("merged ... as [Commit3] b2701e2"), and the other commits are listed on their own
    listed = without_repeats(state["pr_hits"], hits)
    assert listed and hits[0].sha not in {c.sha for c in listed}
    text = state["context"].text
    assert re.search(rf"as \[Commit\d+\] {hits[0].sha[:7]} \(similarity", text) and text.count(hits[0].sha[:7]) == 1

    # The tags in the answer resolve to real SHAs and people
    answer = state["answer"]
    assert answer.grounded and answer.invalid_tags == []
    citations = {c.label: c for c in answer.citations}
    assert citations["Commit1"].ref_id in {c.sha for c in hits} and len(citations["Commit1"].ref_id) == 40
    assert citations["Contributor1"].ref_id == experts[0].contributor.contributor_id
    assert citations["Contributor1"].ref_id.startswith(("github:", "email:"))

    # The answer LLM saw real data, but no email addresses
    sent_to_answer_llm = llm.received[1][-1].content
    assert listed[0].sha[:7] in sent_to_answer_llm and TOPIC in sent_to_answer_llm
    assert "@" not in state["context"].text

    # The graph explorer gets a path built from real IDs, with mehdy's review of #174
    node_ids = {n.id for n in answer.nodes}
    assert listed[0].sha in node_ids and jira.pr_key in node_ids and f"topic:{TOPIC}" in node_ids
    assert any(e.type == "MATCHED" and e.target == listed[0].sha for e in answer.edges)
    assert any(e.type == "REVIEWED" and e.target == jira.pr_key for e in answer.edges)
    # ...and #174 linked to the commit it became
    assert any(e.type == "INCLUDES" and e.source == jira.pr_key and e.target == hits[0].sha for e in answer.edges)


def test_unsupported_question_never_touches_the_graph(real_graph, monkeypatch):
    from retrieval import neo4j_search

    monkeypatch.setattr(neo4j_search, "search_commits", lambda *a, **k: pytest.fail("graph was searched"))
    llm = FakeChatModel(responses=['{"type": "unsupported"}'])
    state = answer_question("Who is the worst developer?", llm)
    assert not state["answer"].grounded and len(llm.received) == 1
