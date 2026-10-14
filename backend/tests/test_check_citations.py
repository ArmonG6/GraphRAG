from app.llm.context_assembly import Citation
from app.llm.prompts.answer_generation import check_citations

TABLE = {
    "Contributor1": Citation(label="Contributor1", kind="contributor", ref_id="c-ada", title="Ada Park"),
    "Contributor2": Citation(label="Contributor2", kind="contributor", ref_id="c-dependabot", title="dependabot[bot]"),
    "Commit2": Citation(label="Commit2", kind="commit", ref_id="b" * 40, title="Add TTL"),
    "PR1": Citation(label="PR1", kind="pr", ref_id="acme/shop#12", title="Cache PR"),
}


def _labels(citations):
    return [c.label for c in citations]


def test_normal_tags_map_to_real_ids():
    valid, invalid = check_citations("Ada Park [Contributor1] wrote it [Commit2].", TABLE)
    assert [(c.label, c.ref_id) for c in valid] == [("Contributor1", "c-ada"), ("Commit2", "b" * 40)]
    assert invalid == []


def test_made_up_tag_is_invalid():
    valid, invalid = check_citations("Ada [Contributor1] and Bob [Contributor9].", TABLE)
    assert _labels(valid) == ["Contributor1"]
    assert invalid == ["Contributor9"]


def test_several_tags_in_one_bracket():
    valid, invalid = check_citations("Ada built it [Contributor1, Commit2; PR1] [Contributor1 Commit7]", TABLE)
    assert _labels(valid) == ["Contributor1", "Commit2", "PR1"]
    assert invalid == ["Commit7"]


def test_wrong_capitalization_is_matched():
    valid, _ = check_citations("Ada [contributor1] reviewed [pr1].", TABLE)
    assert _labels(valid) == ["Contributor1", "PR1"]


def test_bracketed_names_and_paths_are_not_citations():
    valid, invalid = check_citations(
        "dependabot[bot] [Contributor2] bumped a dependency; see [cache/lru.py] and [1].", TABLE)
    assert _labels(valid) == ["Contributor2"]
    assert invalid == []


def test_repeats_are_listed_once_in_first_appearance_order():
    valid, invalid = check_citations("[PR1] [Contributor1] [PR1] [Commit9] [Contributor1] [Commit9]", TABLE)
    assert _labels(valid) == ["PR1", "Contributor1"]
    assert invalid == ["Commit9"]


def test_answer_without_tags():
    assert check_citations("I couldn't find anything about that.", TABLE) == ([], [])


def test_empty_lookup_table_makes_every_tag_invalid():
    assert check_citations("Ada [Contributor1]", {}) == ([], ["Contributor1"])
