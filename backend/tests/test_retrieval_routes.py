from datetime import date

from app.llm.chain import TOPICAL_EXPERT_COMPONENTS, retrieve_structural, retrieve_topical, top_components
from app.llm.llm_output_schemas import QueryPlan
from retrieval.vector_search import search_commits_by_topic, search_prs_by_topic

CACHE, API, STORAGE = "acme/shop:cache", "acme/shop:api", "acme/shop:storage"


def _people(rows):
    return [r.contributor.contributor_id for r in rows]


# --- Structural -----------------------------------------------------------------------

def test_person_question_fetches_profile_only():
    update = retrieve_structural(QueryPlan(type="structural", person="Ada"))
    assert update["profile"].contributor.contributor_id == "c-ada"
    assert "experts" not in update and "contributors" not in update
    assert update["notes"] == []


def test_component_question_fetches_experts_and_contributors():
    update = retrieve_structural(QueryPlan(type="structural", component="cache"))
    assert _people(update["experts"]) == ["c-ada", "c-sam"]
    assert _people(update["contributors"]) == ["c-ada", "c-sam"]
    assert "profile" not in update


def test_person_and_component_fetches_both():
    update = retrieve_structural(QueryPlan(type="structural", person="Sam Lee", component="api"))
    assert update["profile"].contributor.contributor_id == "c-sam"
    assert update["experts"] and update["contributors"]


def test_unknown_person_gives_empty_profile():
    assert retrieve_structural(QueryPlan(type="structural", person="Grace Hopper"))["profile"] is None


# --- Topical ----------------------------------------------------------------------------

def test_topical_searches_then_walks_to_experts_of_top_components():
    update = retrieve_topical(QueryPlan(type="topical", topic_text="caching logic"))
    assert update["commit_hits"] and update["pr_hits"]
    # cache is touched by every hit, api by one commit: cache experts first, then api experts.
    assert [(r.component_key, r.contributor.contributor_id) for r in update["experts"]] == [
        (CACHE, "c-ada"), (CACHE, "c-sam"), (API, "c-sam"), (API, "c-ada"),
    ]


def test_only_the_top_components_get_expert_lookups():
    commits, prs = search_commits_by_topic("product"), search_prs_by_topic("product")
    touched = {key for hit in [*commits, *prs] for key in hit.component_keys}
    assert touched == {CACHE, API, STORAGE}  # "product" touches all three components
    assert top_components(commits, prs, TOPICAL_EXPERT_COMPONENTS) == [CACHE, API]
    experts = retrieve_topical(QueryPlan(type="topical", topic_text="product"))["experts"]
    assert {r.component_key for r in experts} == {CACHE, API}


def test_topical_filters_are_passed_to_search():
    update = retrieve_topical(QueryPlan(type="topical", topic_text="uploads", component="storage"))
    assert all(STORAGE in h.component_keys for h in update["commit_hits"] + update["pr_hits"])
    assert retrieve_topical(QueryPlan(type="topical", topic_text="cache", repo="other/repo"))["commit_hits"] == []


def test_topical_with_person_also_fetches_profile():
    update = retrieve_topical(QueryPlan(type="topical", topic_text="caching", person="Ada"))
    assert update["profile"].contributor.contributor_id == "c-ada"
    assert "profile" not in retrieve_topical(QueryPlan(type="topical", topic_text="caching"))


def test_topic_with_no_hits_gives_no_experts():
    update = retrieve_topical(QueryPlan(type="topical", topic_text="kubernetes helm charts"))
    assert update["commit_hits"] == [] and update["pr_hits"] == [] and update["experts"] == []


# --- Time range note ------------------------------------------------------------------------

def test_a_time_limit_the_lookups_cannot_read_is_noted():
    note = 'The time limit "recently" could not be applied; results cover all history.'
    update = retrieve_structural(QueryPlan(type="structural", person="Ada", component="cache", time_range="recently"))
    assert update["notes"] == [note] and "period" not in update
    assert update["profile"].period_components is None  # all history


def test_a_time_limit_the_topic_search_cannot_read_is_noted():
    update = retrieve_topical(QueryPlan(type="topical", topic_text="cache", time_range="recently"))
    assert update["notes"] == ['The time limit "recently" could not be applied; results cover all history.']
    assert "period" not in update and update["commit_hits"]  # all history was searched


def test_root_and_test_folders_only_count_for_experts_when_nothing_else_was_touched():
    from datetime import datetime, timezone

    from retrieval.models import CommitHit, ContributorRef

    def hit(*components):
        return CommitHit(sha="a" * 40, repo="o/r", message="m", committed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                         author=ContributorRef(contributor_id="github:1", display_name="Ada"),
                         component_keys=[f"o/r:{c}" for c in components], similarity=0.5)

    busy = [hit("(root)", "testing", "traverser"), hit("(root)", "testing", "config"), hit("(root)", "traverser")]
    assert top_components(busy, [], 2) == ["o/r:traverser", "o/r:config"]
    assert top_components([hit("(root)"), hit("(root)", "tests")], [], 2) == ["o/r:(root)", "o/r:tests"]


# --- Component names that match no component ------------------------------------------------

def test_a_component_question_about_a_non_component_is_searched_as_a_topic():
    # "caching logic" is no component name; it was searched for, so the question still gets an answer
    update = retrieve_structural(QueryPlan(type="structural", component="caching logic", time_range="this year"))
    assert update["plan"] == QueryPlan(type="topical", topic_text="caching logic", time_range="this year")
    assert update["commit_hits"] and update["experts"]
    assert "contributors" not in update
    assert update["notes"][-1] == 'No component is called "caching logic", so it was searched for as a topic.'
    assert update["notes"][0].startswith('Time limit "this year": the commit and pull request searches only covered')


def test_a_known_component_is_still_looked_up_directly():
    update = retrieve_structural(QueryPlan(type="structural", component="cache"))
    assert "plan" not in update and "commit_hits" not in update and update["contributors"]


def test_a_topic_filter_on_a_non_component_searches_everything_and_says_so():
    update = retrieve_topical(QueryPlan(type="topical", topic_text="caching", component="payments"))
    assert update["commit_hits"]  # the filter would have matched nothing
    assert update["notes"] == ['No component is called "payments", so the search covers the whole repository.']


def test_component_names_are_matched_in_the_question_s_repository(monkeypatch):
    from retrieval import traversal

    asked = []
    monkeypatch.setattr(traversal, "resolve_component_key",
                        lambda component, repo=None, repos=None: asked.append((component, repo)) or CACHE)
    retrieve_structural(QueryPlan(type="structural", component="cache", repo="acme/shop"))
    retrieve_topical(QueryPlan(type="topical", topic_text="caching", component="cache", repo="acme/shop"))
    # every match of the question's own name carries its repository (lookups then use the full key)
    assert [call for call in asked if call[0] == "cache"] == [("cache", "acme/shop"), ("cache", "acme/shop")]
