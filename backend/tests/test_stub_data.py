"""The fake repo must be internally consistent and contain the scenarios other tests rely on."""

from retrieval import stub_data as s

STORAGE = f"{s.REPO}:storage"
CACHE = f"{s.REPO}:cache"


# --- Referential integrity ---------------------------------------------------------

def test_every_commit_points_at_known_people_and_components():
    for c in s.COMMITS:
        assert s.CONTRIBUTORS[c.author.contributor_id] == c.author
        assert set(c.component_keys) <= set(s.COMPONENTS)
        assert all(f.startswith(f"{s.REPO}:") for f in c.file_keys)


def test_every_pull_request_points_at_known_people_commits_and_components():
    for pr in s.PULL_REQUESTS:
        assert pr.author.contributor_id in s.CONTRIBUTORS
        assert all(r.contributor_id in s.CONTRIBUTORS for r in pr.reviewers)
        assert all(sha in s.COMMITS_BY_SHA for sha in pr.commit_shas)
        assert set(pr.component_keys) <= set(s.COMPONENTS)


def test_ids_are_unique():
    assert len(s.COMMITS_BY_SHA) == len(s.COMMITS)
    assert len(s.PULL_REQUESTS_BY_KEY) == len(s.PULL_REQUESTS)


def test_every_expert_score_has_matching_activity():
    activity = {(r.contributor.contributor_id, r.component_key) for r in s.CONTRIBUTOR_ROWS}
    assert set(s.EXPERT_SCORES) <= activity
    assert len(s.EXPERT_ROWS) == len(s.EXPERT_SCORES)


# --- Built-in scenarios -------------------------------------------------------------

def test_storage_has_a_single_contributor():
    people = {r.contributor.contributor_id for r in s.CONTRIBUTOR_ROWS if r.component_key == STORAGE}
    assert people == {"c-samantha"}


def test_sam_has_cache_expertise_from_reviews_only():
    row = next(r for r in s.EXPERT_ROWS if r.contributor.contributor_id == "c-sam" and r.component_key == CACHE)
    assert row.commit_count == 0
    assert row.review_count == 2


def test_sam_is_an_ambiguous_name():
    matches = [c for c in s.CONTRIBUTORS.values() if "sam" in c.display_name.lower()]
    assert len(matches) == 2


def test_bot_has_activity_but_no_expertise():
    assert s.BOT.is_bot
    assert any(r.contributor.contributor_id == s.BOT.contributor_id for r in s.CONTRIBUTOR_ROWS)
    assert all(r.contributor.contributor_id != s.BOT.contributor_id for r in s.EXPERT_ROWS)


def test_squash_merged_pr_has_no_commits():
    assert s.PULL_REQUESTS_BY_KEY[f"{s.REPO}#18"].commit_shas == []
