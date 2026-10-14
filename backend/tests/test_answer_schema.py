import pytest
from pydantic import ValidationError

from app.llm.context_assembly import Citation, PathEdge, PathNode
from app.llm.llm_output_schemas import AnswerResult

ADA = Citation(label="Contributor1", kind="contributor", ref_id="c-ada", title="Ada Park")
CACHE = Citation(label="Component1", kind="component", ref_id="acme/shop:cache", title="cache")


def test_grounded_when_citing_real_sources_only():
    assert AnswerResult(text="Ada [Contributor1]", citations=[ADA]).grounded


def test_not_grounded_with_an_invalid_tag():
    assert not AnswerResult(text="Ada [Contributor1], Bob [Contributor9]", citations=[ADA],
                            invalid_tags=["Contributor9"]).grounded


def test_not_grounded_without_citations():
    assert not AnswerResult(text="I couldn't find anything about that.").grounded


def test_round_trips_through_json_and_includes_grounded():
    result = AnswerResult(
        text="Ada [Contributor1] knows [Component1].", citations=[ADA, CACHE],
        nodes=[PathNode(id="c-ada", kind="contributor", label="Ada Park"),
               PathNode(id="acme/shop:cache", kind="component", label="cache")],
        edges=[PathEdge(source="c-ada", target="acme/shop:cache", type="EXPERT_IN", properties={"score": 0.92})],
    )
    data = result.model_dump(mode="json")
    assert data["grounded"] is True
    del data["grounded"]  # computed, not an input
    assert AnswerResult.model_validate(data) == result


def test_duplicate_citations_are_rejected():
    with pytest.raises(ValidationError):
        AnswerResult(text="x", citations=[ADA, ADA])


def test_tag_cannot_be_valid_and_invalid():
    with pytest.raises(ValidationError):
        AnswerResult(text="x", citations=[ADA], invalid_tags=["Contributor1"])
