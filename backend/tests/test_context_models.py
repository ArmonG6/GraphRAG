import pytest
from pydantic import ValidationError

from app.llm.context_assembly import TAG_PREFIX, AssembledContext, Citation, PathEdge, PathNode


def _citation(label="Commit1", kind="commit", ref_id="a" * 40, title="Add LRU cache"):
    return Citation(label=label, kind=kind, ref_id=ref_id, title=title)


def test_assembled_context_round_trips_through_json():
    ctx = AssembledContext(
        text="[Contributor1] Ada Park ...",
        citations={"Contributor1": _citation("Contributor1", "contributor", "c-ada", "Ada Park")},
        nodes=[PathNode(id="c-ada", kind="contributor", label="Ada Park"),
               PathNode(id="acme/shop:cache", kind="component", label="cache")],
        edges=[PathEdge(source="c-ada", target="acme/shop:cache", type="EXPERT_IN", properties={"score": 0.92})],
        omitted={"commits": 2},
    )
    assert AssembledContext.model_validate_json(ctx.model_dump_json()) == ctx


@pytest.mark.parametrize("label", [f"{prefix}12" for prefix in TAG_PREFIX.values()])
def test_every_tag_prefix_is_a_valid_label(label):
    _citation(label=label)


@pytest.mark.parametrize("label", ["C1", "User1", "Commit", "[Commit1]", "commit1", "Commit1x"])
def test_malformed_labels_are_rejected(label):
    with pytest.raises(ValidationError):
        _citation(label=label)


def test_citation_keys_must_match_labels():
    with pytest.raises(ValidationError):
        AssembledContext(text="", citations={"Commit2": _citation("Commit1")})


def test_unknown_edge_type_is_rejected():
    with pytest.raises(ValidationError):
        PathEdge(source="a", target="b", type="LIKES")
