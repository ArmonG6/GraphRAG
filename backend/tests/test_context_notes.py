import re

from app.llm.context_assembly import EMPTY_CONTEXT, NOTE_CHARS, TAG_PATTERN, assemble_context
from retrieval.traversal import get_experts_for_component
from retrieval.vector_search import search_commits_by_topic

TIME_NOTE = 'The time limit "last 3 months" could not be applied; results cover all history.'


def _data():
    return dict(topic="caching logic", experts=get_experts_for_component("cache"),
                commit_hits=search_commits_by_topic("caching logic"))


def test_notes_come_first():
    ctx = assemble_context(**_data(), notes=[TIME_NOTE])
    assert ctx.text.startswith(f"## Notes\n- {TIME_NOTE}\n\n## Experts on [Component1] cache")


def test_no_notes_means_no_notes_section():
    assert "## Notes" not in assemble_context(**_data()).text
    assert "## Notes" not in assemble_context(**_data(), notes=["", "   "]).text


def test_notes_do_not_change_tags_or_path():
    with_notes, without = assemble_context(**_data(), notes=[TIME_NOTE]), assemble_context(**_data())
    assert with_notes.citations == without.citations
    assert (with_notes.nodes, with_notes.edges) == (without.nodes, without.edges)


def test_notes_are_never_cut_and_total_stays_within_limit():
    full = assemble_context(**_data())
    ctx = assemble_context(**_data(), notes=[TIME_NOTE], max_chars=len(full.text))
    assert TIME_NOTE in ctx.text
    assert len(ctx.text) <= len(full.text)
    assert ctx.omitted  # the notes' space came out of the data, so something was cut
    assert set(re.findall(rf"\[({TAG_PATTERN})\]", ctx.text)) == set(ctx.citations)


def test_long_notes_are_shortened():
    ctx = assemble_context(notes=["word " * 200])
    note_line = ctx.text.splitlines()[1]
    assert len(note_line) <= len("- ") + NOTE_CHARS


def test_notes_alone_are_not_data():
    ctx = assemble_context(notes=[TIME_NOTE])
    assert ctx.citations == {}
    assert ctx.text == f"## Notes\n- {TIME_NOTE}\n\n{EMPTY_CONTEXT}"
