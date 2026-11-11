import pytest
from pydantic import ValidationError

from app.llm.llm_output_schemas import QueryPlan


@pytest.mark.parametrize("query_type", ["structural", "query", "topical", "unsupported"])
def test_each_type_is_valid(query_type):
    assert QueryPlan(type=query_type).type == query_type


def test_unknown_type_is_rejected():
    with pytest.raises(ValidationError):
        QueryPlan(type="opinion")


def test_fields_default_to_empty():
    plan = QueryPlan(type="unsupported")
    assert (plan.topic_text, plan.repo, plan.component, plan.person, plan.time_range) == (None,) * 5


def test_fields_match_the_agreed_design():
    assert set(QueryPlan.model_fields) == {"reason", "type", "topic_text", "repo", "component", "person", "time_range"}


def test_round_trips_through_json():
    plan = QueryPlan(type="topical", topic_text="caching logic", time_range="last 6 months")
    assert QueryPlan.model_validate_json(plan.model_dump_json()) == plan


def test_schema_sent_to_llm_carries_instructions():
    schema = QueryPlan.model_json_schema()
    assert "Fill in only what the question actually says" in schema["description"]
    assert all(prop.get("description") for prop in schema["properties"].values())
    assert "choose unsupported" in schema["properties"]["type"]["description"]
