from retrieval import stub_data
from retrieval.traversal import (
    get_component_contributors,
    get_contributor_activity,
    get_experts_for_component,
    resolve_component_key,
)
from retrieval.vector_search import search_commits_by_topic, search_prs_by_topic

CACHE = "acme/shop:cache"


def _ids(rows):
    return [r.contributor.contributor_id for r in rows]


# --- Component resolution ----------------------------------------------------------

def test_component_accepts_name_or_key_case_insensitive():
    assert resolve_component_key("cache") == CACHE
    assert resolve_component_key(" Cache/ ") == CACHE
    assert resolve_component_key(CACHE) == CACHE
    assert resolve_component_key("cache", repo="other/repo") is None
    assert resolve_component_key("billing") is None


# --- Topic search --------------------------------------------------------------------

def test_commit_search_finds_cache_commits_first():
    hits = search_commits_by_topic("caching logic")
    assert hits, "expected cache commits"
    assert all(0 < h.similarity <= 1 for h in hits)
    assert hits == sorted(hits, key=lambda h: h.similarity, reverse=True)
    assert all(h.author.contributor_id == "c-ada" for h in hits)


def test_commit_search_filters_by_component_and_repo():
    assert all("acme/shop:storage" in h.component_keys for h in search_commits_by_topic("uploads", component="storage"))
    assert search_commits_by_topic("cache", component="storage") == []
    assert search_commits_by_topic("cache", repo="other/repo") == []
    assert search_commits_by_topic("cache", component="billing") == []


def test_commit_search_respects_limit_and_ignores_unrelated_topics():
    assert len(search_commits_by_topic("cache", limit=1)) == 1
    assert search_commits_by_topic("kubernetes helm charts") == []


def test_pr_search_returns_reviewers():
    hits = search_prs_by_topic("cache")
    assert hits[0].pr_key == "acme/shop#12"
    assert {(r.contributor_id, r.state) for r in hits[0].reviewers} == {
        ("c-sam", "CHANGES_REQUESTED"), ("c-sam", "APPROVED"),
    }


def test_pr_search_finds_squash_merged_pr_by_component():
    hits = search_prs_by_topic("uploads", component="storage")
    assert [h.pr_key for h in hits] == ["acme/shop#18"]
    assert hits[0].commit_shas == []


# --- Experts / contributors ---------------------------------------------------------

def test_experts_are_ranked_and_include_review_only_expertise():
    rows = get_experts_for_component("cache")
    assert _ids(rows) == ["c-ada", "c-sam"]
    assert rows[1].commit_count == 0 and rows[1].review_count == 2


def test_experts_exclude_bots_and_respect_limit():
    assert "c-dependabot" not in _ids(get_experts_for_component("api"))
    assert len(get_experts_for_component("api", limit=1)) == 1
    assert get_experts_for_component("billing") == []


def test_component_contributors_show_single_owner_and_flag_bots():
    assert _ids(get_component_contributors("storage")) == ["c-samantha"]
    api = get_component_contributors("api")
    assert "c-dependabot" in _ids(api)
    assert next(r for r in api if r.contributor.contributor_id == "c-dependabot").contributor.is_bot


# --- Contributor profile ------------------------------------------------------------

def test_profile_aggregates_activity():
    p = get_contributor_activity("Ada Park")
    assert p.contributor.contributor_id == "c-ada"
    assert (p.commit_count, p.pr_count, p.review_count) == (3, 1, 1)
    assert [r.component_key for r in p.top_components] == [CACHE, "acme/shop:api"]
    assert p.recent_commits == sorted(p.recent_commits, key=lambda c: c.committed_at, reverse=True)
    assert p.first_active <= p.last_active
    assert p.other_matches == []


def test_profile_matches_login_with_at_sign():
    assert get_contributor_activity("@sortiz").contributor.contributor_id == "c-samantha"


def test_ambiguous_name_prefers_whole_word_and_lists_others():
    p = get_contributor_activity("sam")
    assert p.contributor.contributor_id == "c-sam"
    assert [m.contributor_id for m in p.other_matches] == ["c-samantha"]


def test_unknown_or_empty_name_returns_none():
    assert get_contributor_activity("Grace Hopper") is None
    assert get_contributor_activity("  ") is None


# --- Callers cannot corrupt the shared fake data -------------------------------------

def test_results_are_copies():
    get_experts_for_component("cache")[0].score = -1
    get_contributor_activity("ada").contributor.display_name = "changed"
    search_commits_by_topic("cache")[0].author.display_name = "changed"
    assert get_experts_for_component("cache")[0].score == 0.92
    assert stub_data.ADA.display_name == "Ada Park"
    assert all(c.author.display_name != "changed" for c in stub_data.COMMITS)
