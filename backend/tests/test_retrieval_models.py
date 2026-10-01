from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from retrieval.models import (
    CommitHit,
    CommitRef,
    ContributorProfile,
    ContributorRef,
    ContributorRow,
    ExpertRow,
    PullRequestHit,
    ReviewerRef,
)

NOW = datetime(2026, 9, 30, tzinfo=timezone.utc)
ADA = ContributorRef(contributor_id="c-ada", display_name="Ada", github_login="ada")


def _commit(**overrides):
    fields = dict(sha="a" * 40, repo="acme/shop", message="Add LRU cache", committed_at=NOW, author=ADA, similarity=0.9)
    return CommitHit(**(fields | overrides))


def _expert(**overrides):
    fields = dict(contributor=ADA, component_key="acme/shop:cache", commit_count=3, lines_changed=120, score=0.8)
    return ExpertRow(**(fields | overrides))


def test_all_models_round_trip_through_json():
    pr = PullRequestHit(
        pr_key="acme/shop#7", repo="acme/shop", number=7, title="Cache layer", created_at=NOW, author=ADA,
        reviewers=[ReviewerRef(contributor_id="c-bo", display_name="Bo", state="CHANGES_REQUESTED", submitted_at=NOW)],
        similarity=0.75,
    )
    profile = ContributorProfile(
        contributor=ADA, top_components=[_expert()],
        recent_commits=[CommitRef(sha="b" * 40, repo="acme/shop", message="Fix TTL", committed_at=NOW, author=ADA)],
    )
    for model in (_commit(), pr, _expert(), profile):
        assert type(model).model_validate_json(model.model_dump_json()) == model


def test_expert_row_is_a_contributor_row():
    assert isinstance(_expert(), ContributorRow)


@pytest.mark.parametrize("bad", [-0.1, 1.5])
def test_similarity_must_be_between_0_and_1(bad):
    with pytest.raises(ValidationError):
        _commit(similarity=bad)


def test_unknown_review_state_is_rejected():
    with pytest.raises(ValidationError):
        ReviewerRef(contributor_id="c-bo", display_name="Bo", state="PENDING")


def test_negative_counts_are_rejected():
    with pytest.raises(ValidationError):
        _expert(commit_count=-1)
