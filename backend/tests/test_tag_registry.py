from app.llm.context_assembly import TagRegistry


def test_same_entity_gets_same_tag():
    reg = TagRegistry()
    assert reg.tag("contributor", "c-ada", "Ada Park") == "Contributor1"
    assert reg.tag("contributor", "c-sam", "Sam Lee") == "Contributor2"
    assert reg.tag("contributor", "c-ada", "Ada Park") == "Contributor1"
    assert list(reg.citations) == ["Contributor1", "Contributor2"]


def test_each_kind_counts_separately():
    reg = TagRegistry()
    assert reg.tag("commit", "sha-1", "Add cache") == "Commit1"
    assert reg.tag("pr", "acme/shop#12", "Cache PR") == "PR1"
    assert reg.tag("commit", "sha-2", "Add TTL") == "Commit2"
    assert reg.tag("file", "acme/shop:cache/lru.py", "cache/lru.py") == "File1"


def test_same_id_of_different_kinds_gets_different_tags():
    reg = TagRegistry()
    assert reg.tag("row", "1", "row 1") == "Row1"
    assert reg.tag("commit", "1", "commit 1") == "Commit1"


def test_citation_records_real_id_and_title():
    reg = TagRegistry()
    reg.tag("commit", "f" * 40, "Add LRU cache")
    c = reg.citations["Commit1"]
    assert (c.kind, c.ref_id, c.title) == ("commit", "f" * 40, "Add LRU cache")


def test_rollback_removes_only_tags_created_after_checkpoint():
    reg = TagRegistry()
    reg.tag("contributor", "c-ada", "Ada Park")
    mark = reg.checkpoint()
    reg.tag("commit", "sha-1", "Add cache")
    reg.tag("contributor", "c-sam", "Sam Lee")
    reg.tag("contributor", "c-ada", "Ada Park")  # existing tag, not new
    reg.rollback(mark)
    assert list(reg.citations) == ["Contributor1"]
    assert reg.tag("contributor", "c-ada", "Ada Park") == "Contributor1"


def test_numbering_has_no_gaps_after_rollback():
    reg = TagRegistry()
    reg.tag("commit", "sha-1", "one")
    mark = reg.checkpoint()
    reg.tag("commit", "sha-2", "two")
    reg.rollback(mark)
    assert reg.tag("commit", "sha-3", "three") == "Commit2"
    assert reg.tag("commit", "sha-2", "two") == "Commit3"  # forgotten, so it's new again


def test_citations_property_is_a_copy():
    reg = TagRegistry()
    reg.tag("commit", "sha-1", "one")
    reg.citations.clear()
    assert list(reg.citations) == ["Commit1"]
