import logging

from app.llm.llm_provider import FakeChatModel
from app.llm.context_assembly import assemble_context
from app.llm.prompts.answer_generation import FAILED_ANSWER, NO_DATA_ANSWER, generate_answer
from retrieval.models import QueryError, QueryResult
from retrieval.traversal import get_experts_for_component
from retrieval.vector_search import search_commits_by_topic

QUESTION = "Who knows the caching logic?"


def _context():
    return assemble_context(topic="caching logic", experts=get_experts_for_component("cache"),
                            commit_hits=search_commits_by_topic("caching logic"))


def test_normal_answer_is_grounded_with_citations_and_path():
    ctx = _context()
    fake = FakeChatModel(responses=["Ada Park [Contributor1] knows the cache [Component1] best [Commit1]."])
    result = generate_answer(QUESTION, ctx, fake)
    assert result.grounded
    assert [c.label for c in result.citations] == ["Contributor1", "Component1", "Commit1"]
    assert result.citations[0].ref_id == "c-ada"
    assert result.invalid_tags == []
    assert (result.nodes, result.edges) == (ctx.nodes, ctx.edges)


def test_prompt_sent_to_llm_contains_context_and_question():
    ctx = _context()
    fake = FakeChatModel(responses=["Ada Park [Contributor1]."])
    generate_answer(f"  {QUESTION}  ", ctx, fake)
    final = fake.received[0][-1].content
    assert final == f"Context:\n{ctx.text}\n\nQuestion: {QUESTION}"


def test_made_up_tag_is_flagged_and_logged(caplog):
    fake = FakeChatModel(responses=["Ada [Contributor1] and Bob [Contributor9] know it."])
    with caplog.at_level(logging.WARNING):
        result = generate_answer(QUESTION, _context(), fake)
    assert result.invalid_tags == ["Contributor9"]
    assert not result.grounded
    assert result.text == "Ada [Contributor1] and Bob [Contributor9] know it."  # answer kept, only flagged
    assert "Contributor9" in caplog.text


def test_answer_without_citations_is_not_grounded():
    result = generate_answer(QUESTION, _context(), FakeChatModel(responses=["Someone knows it."]))
    assert result.citations == [] and not result.grounded


def test_nothing_to_cite_skips_the_llm():
    failed_query = QueryResult(ok=False, query="MATC", error=QueryError(kind="syntax", message="bad"))
    for ctx in (assemble_context(),                              # nothing retrieved
                assemble_context(experts=get_experts_for_component("cache"), max_chars=10),  # all cut
                assemble_context(cypher=failed_query)):           # failed query
        fake = FakeChatModel(responses=[])
        result = generate_answer(QUESTION, ctx, fake)
        assert result.text == NO_DATA_ANSWER
        assert not result.grounded
        assert fake.received == []


def test_a_query_that_found_nothing_is_still_answered_when_told_so():
    empty = assemble_context(cypher=QueryResult(ok=True, query="MATCH (c:Component) WHERE false RETURN c.name AS component"))
    fake = FakeChatModel(responses=["The query looked for components with no files; it found none."])
    result = generate_answer("Which components have no files?", empty, fake, empty_is_answer=True)
    assert result.text == "The query looked for components with no files; it found none."
    assert "Query returned no rows." in fake.received[0][-1].content
    assert result.citations == [] and not result.grounded


def test_llm_failure_returns_apology_and_keeps_path(caplog):
    ctx = _context()
    with caplog.at_level(logging.WARNING):
        result = generate_answer(QUESTION, ctx, FakeChatModel(responses=[]))  # raises: no responses left
    assert result.text == FAILED_ANSWER
    assert not result.grounded
    assert result.nodes == ctx.nodes
    assert "Answer generation failed" in caplog.text


def test_empty_llm_reply_returns_apology():
    assert generate_answer(QUESTION, _context(), FakeChatModel(responses=["   "])).text == FAILED_ANSWER


def test_a_notes_section_written_like_a_citation_is_removed():
    # The Notes section has no tag; a model that cites it anyway must not leave "[Notes]" in the answer.
    fake = FakeChatModel(responses=[
        "No component is called that, so I searched by topic [Notes]. Ada Park [Contributor1] knows the cache "
        "[Component1] [NOTE]."])
    result = generate_answer(QUESTION, _context(), fake)
    assert result.text == ("No component is called that, so I searched by topic. Ada Park [Contributor1] "
                           "knows the cache [Component1].")
    assert [c.label for c in result.citations] == ["Contributor1", "Component1"] and result.invalid_tags == []


def test_a_link_labelled_notes_is_not_removed():
    fake = FakeChatModel(responses=["Ada Park [Contributor1] wrote the [notes](https://example.com/notes)."])
    result = generate_answer(QUESTION, _context(), fake)
    assert result.text == "Ada Park [Contributor1] wrote the [notes](https://example.com/notes)."
