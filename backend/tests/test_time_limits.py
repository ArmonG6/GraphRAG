"""Time limits on topic searches (Route A) and person and component lookups (Route B).

The made-up acme/shop repository (retrieval/stub_data.py) has three cache commits:
fc8091d (3 Aug 2026), 270f7ff (10 Aug) and 097f9ba (2 Sep), and one cache pull request,
#12 (3 Aug). "Today" is fixed at 11 Nov 2026, so the expected dates never change.
"""

import os
from datetime import date, datetime, timezone

import pytest

from app.llm.chain import build_pipeline, retrieve_structural, retrieve_topical
from app.llm.context_assembly import assemble_context
from app.llm.llm_output_schemas import QueryPlan
from app.llm.llm_provider import FakeChatModel
from app.llm.progress import stream_question
from retrieval import stub_data, traversal
from retrieval.period import within
from retrieval.vector_search import search_commits_by_topic, search_prs_by_topic

TODAY = date(2026, 11, 11)


def _topical(topic: str, time_range: str | None) -> QueryPlan:
    return QueryPlan(type="topical", topic_text=topic, time_range=time_range)


def _shas(hits) -> list[str]:
    return [hit.sha[:7] for hit in hits]


# --- The searches ---------------------------------------------------------------------------

def test_searches_keep_to_the_dates():
    assert _shas(search_commits_by_topic("cache", since=date(2026, 9, 1))) == ["097f9ba"]
    assert _shas(search_commits_by_topic("cache", until=date(2026, 8, 10))) == ["fc8091d"]  # until isn't included
    assert search_prs_by_topic("cache", since=date(2026, 9, 1)) == []
    assert [pr.pr_key for pr in search_prs_by_topic("cache", until=date(2026, 9, 1))] == ["acme/shop#12"]


def test_within_counts_since_but_not_until():
    at = datetime(2026, 9, 1, tzinfo=timezone.utc)
    assert within(at, date(2026, 9, 1), None) and not within(at, None, date(2026, 9, 1))
    assert within(datetime(2026, 8, 31, 23, 59), None, date(2026, 9, 1))  # no time zone is read as UTC
    assert within(at, None, None)


# --- The topic route -------------------------------------------------------------------------

def test_a_topic_search_keeps_to_the_time_limit():
    update = retrieve_topical(_topical("cache", "since September"), today=TODAY)
    assert _shas(update["commit_hits"]) == ["097f9ba"] and update["pr_hits"] == []
    assert update["period"] == "2026-09-01 to today"
    assert "earlier_commit_hits" not in update
    assert update["notes"] == ['Time limit "since September": the commit and pull request searches only covered '
                               "2026-09-01 to today. Expert scores cover each person's whole history."]
    search, prs = update["tool_calls"][:2]
    assert search.inputs == {"topic": "cache", "since": date(2026, 9, 1)}  # no until: up to today
    assert "from 2026-09-01 to today" in search.reason and "from 2026-09-01 to today" in prs.reason
    assert update["experts"]  # experts of the components the match touched, from all history


def test_nothing_in_the_period_falls_back_to_the_latest_earlier_matches():
    update = retrieve_topical(_topical("cache", "in July 2026"), today=TODAY)
    assert update["commit_hits"] == [] and update["pr_hits"] == []
    assert _shas(update["earlier_commit_hits"]) == ["097f9ba", "270f7ff", "fc8091d"]  # latest first
    dated, prs, _issues, fallback = update["tool_calls"][:4]
    assert dated.inputs["until"] == date(2026, 8, 1) and "since" not in fallback.inputs
    assert fallback.reason == ('Nothing from 2026-07-01 to 2026-07-31 matched "cache", so find the latest '
                               "matching work from any time.")
    assert update["notes"][-1].startswith("Nothing matching the topic is from 2026-07-01 to 2026-07-31")
    assert {row.component_key for row in update["experts"]} >= {"acme/shop:cache"}  # experts still found


def test_earlier_matches_are_capped_and_never_from_inside_the_period():
    # Only 097f9ba is from September, and it isn't about "storage", so the storage commits come back.
    update = retrieve_topical(_topical("storage uploads", "in September 2026"), today=TODAY)
    assert _shas(update["commit_hits"]) == ["1bb6bfd"]  # "Stream large uploads in chunks", 12 Sep
    assert "earlier_commit_hits" not in update           # something matched, so no fallback
    update = retrieve_topical(_topical("storage", "in August 2026"), today=TODAY)
    assert update["commit_hits"] == []
    assert all(not within(h.committed_at, date(2026, 8, 1), date(2026, 9, 1)) for h in update["earlier_commit_hits"])
    assert 0 < len(update["earlier_commit_hits"]) <= 3


def test_nothing_at_any_time_gives_nothing():
    update = retrieve_topical(_topical("kubernetes helm charts", "last year"), today=TODAY)
    assert update["commit_hits"] == [] and update["experts"] == []
    assert "earlier_commit_hits" not in update
    assert [call.tool for call in update["tool_calls"]] == [
        "search_commits_by_topic", "search_prs_by_topic", "search_issues_by_topic",
        "search_commits_by_topic"]  # the fallback was tried


def test_without_a_time_limit_nothing_changes():
    update = retrieve_topical(_topical("cache", None), today=TODAY)
    assert "period" not in update and update["notes"] == []
    assert update["tool_calls"][0].inputs == {"topic": "cache"}
    assert len(update["commit_hits"]) == 3


# --- What the answer LLM reads ------------------------------------------------------------------

def test_the_context_names_the_period_and_keeps_earlier_matches_apart():
    commits = {c.sha[:7]: c for c in search_commits_by_topic("cache")}
    context = assemble_context(topic="cache", commit_hits=[commits["097f9ba"]], period="2026-09-01 to today",
                               earlier_commit_hits=[commits["270f7ff"]])
    assert '## Commits matching "cache" from 2026-09-01 to today' in context.text
    assert '## Latest commits matching "cache", from outside the time limit' in context.text
    cited = {c.ref_id[:7] for c in context.citations.values() if c.kind == "commit"}
    assert cited == {"097f9ba", "270f7ff"}  # both are tagged, so the answer can cite either
    assert {"097f9ba", "270f7ff"} <= {node.id[:7] for node in context.nodes}  # and both are in the graph


def test_the_answer_llm_reads_the_period_and_the_note():
    # A year in the phrase keeps this test independent of today's date.
    llm = FakeChatModel(responses=[
        '{"type": "topical", "topic_text": "cache", "time_range": "in September 2026"}',
        "Ada Park [Contributor1] invalidated the product cache [Commit1].",
    ])
    final = build_pipeline(llm).invoke({"question": "Who worked on the cache in September 2026?"})
    sent_to_answer_llm = llm.received[1][-1].content
    assert '## Commits matching "cache" from 2026-09-01 to 2026-09-30' in sent_to_answer_llm
    assert 'Time limit "in September 2026": the commit and pull request searches only covered' in sent_to_answer_llm
    assert _shas(final["commit_hits"]) == ["097f9ba"]


def test_the_live_progress_shows_the_period():
    llm = FakeChatModel(responses=[
        '{"type": "topical", "topic_text": "cache", "time_range": "in July 2026"}',
        "Nothing on the cache in July 2026; the latest was Ada Park [Contributor1] in September [Commit1].",
    ])
    events = list(stream_question("Who worked on the cache in July 2026?", llm))
    [search] = [e for e in events if e["type"] == "step" and e["step"] == "retrieve_topical"]
    assert search["detail"].startswith("from 2026-07-01 to 2026-07-31: found 0 commits")
    assert search["detail"].endswith("plus 3 earlier matches")
    assert search["lookups"][0]["inputs"] == {"topic": "cache", "since": "2026-07-01", "until": "2026-08-01"}


def test_stub_commit_dates_are_what_these_tests_assume():
    dates = {c.sha[:7]: c.committed_at.date() for c in stub_data.COMMITS}
    assert (dates["fc8091d"], dates["270f7ff"], dates["097f9ba"]) == (date(2026, 8, 3), date(2026, 8, 10), date(2026, 9, 2))


# --- Person and component lookups (Route B) ------------------------------------------------------

def _lookup(time_range: str | None, *, person: str | None = None, component: str | None = None) -> dict:
    return retrieve_structural(QueryPlan(type="structural", person=person, component=component,
                                         time_range=time_range), today=TODAY)


def _people(rows) -> list[tuple[str, int, int]]:
    return [(r.contributor.display_name, r.commit_count, r.review_count) for r in rows]


def test_a_component_lookup_counts_only_the_period():
    update = _lookup("since September", component="cache")
    assert _people(update["contributors"]) == [("Ada Park", 1, 0)]          # 097f9ba on 2 Sep
    assert update["contributors"][0].last_active.date() == date(2026, 9, 2)
    assert update["experts"] == traversal.get_experts_for_component("cache")  # scores stay all-history
    assert update["period"] == "2026-09-01 to today"
    assert update["notes"] == ['Time limit "since September": activity counts cover 2026-09-01 to today. '
                               "Expert scores and first and last active dates cover all history."]
    experts, contributors = update["tool_calls"]
    assert "since" not in experts.inputs and contributors.inputs["since"] == date(2026, 9, 1)
    assert contributors.reason == "Find everyone who has worked on cache from 2026-09-01 to today, not only its experts."


def test_a_component_nobody_touched_in_the_period_says_so():
    update = _lookup("in July 2026", component="cache")
    assert update["contributors"] == [] and update["experts"]  # experts still say who knows it, and when they last worked on it
    assert update["notes"][-1] == ("Nobody changed or reviewed cache in 2026-07-01 to 2026-07-31; the experts' last "
                                   "active dates show when it was last worked on.")


def test_reviews_count_once_per_pull_request_dated_by_the_latest():
    # Sam Lee reviewed Ada's cache pull request #12 twice, on 6 and 11 August.
    assert _people(traversal.get_component_contributors("cache", since=date(2026, 8, 1), until=date(2026, 9, 1))) == [
        ("Ada Park", 2, 0), ("Sam Lee", 0, 1)]
    after_first = traversal.get_component_contributors("cache", since=date(2026, 8, 8), until=date(2026, 9, 1))
    assert ("Sam Lee", 0, 1) in _people(after_first)                        # the latest review, 11 Aug, is inside
    before_latest = traversal.get_component_contributors("cache", since=date(2026, 8, 1), until=date(2026, 8, 8))
    assert all(name != "Sam Lee" for name, _, _ in _people(before_latest))  # dated 11 Aug, so outside


def test_a_person_lookup_counts_only_the_period():
    update = _lookup("since September", person="Ada")
    profile = update["profile"]
    assert (profile.commit_count, profile.pr_count, profile.review_count) == (1, 0, 0)
    assert [c.sha[:7] for c in profile.recent_commits] == ["097f9ba"]
    assert {r.component_key for r in profile.period_components} == {"acme/shop:api", "acme/shop:cache"}
    assert profile.first_active.date() == date(2026, 8, 3)                  # still all history
    assert profile.top_components                                            # expertise still all history
    assert update["tool_calls"][0].inputs == {"name": "Ada", "since": date(2026, 9, 1)}


def test_a_person_with_nothing_in_the_period():
    profile = _lookup("in July 2026", person="Ada")["profile"]
    assert (profile.commit_count, profile.pr_count, profile.review_count) == (0, 0, 0)
    assert profile.period_components == [] and profile.recent_commits == []
    assert profile.last_active.date() == date(2026, 9, 2)                    # so the answer can say when instead


def test_the_answer_llm_reads_which_counts_are_the_periods():
    update = _lookup("since September", person="Ada", component="cache")
    context = assemble_context(profile=update["profile"], experts=update["experts"],
                               contributors=update["contributors"], period=update["period"])
    text = context.text
    assert "## Contributor profile (counts and recent commits from 2026-09-01 to today; expertise and active dates from all history)" in text
    assert "(all history) · in the period: 1 commit · 0 PRs · 0 PR reviews" in text
    assert "  in the period worked on: " in text and "  expert in (all history): " in text
    assert "(scores, counts and last active dates from all history)" in text
    assert "from 2026-09-01 to today (1 contributor in total)" in text


def test_without_a_time_limit_lookups_are_unchanged():
    update = _lookup(None, person="Ada", component="cache")
    assert update["profile"].period_components is None and "period" not in update and update["notes"] == []
    assert update["contributors"] == traversal.get_component_contributors("cache")
    text = assemble_context(profile=update["profile"], contributors=update["contributors"]).text
    assert "## Contributor profile\n" in text and "all history" not in text


@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1", reason="needs Neo4j with todocheck data; set RUN_NEO4J_TESTS=1")
def test_live_period_counts_match_the_stored_counts_when_given_no_dates(local_env):
    # The period queries count the way ingestion/expertise.py does: with no dates they must give
    # exactly the stored all-history counts, for every person and component, and every person's totals.
    from retrieval import neo4j_traversal
    from retrieval.backend import get_graph_driver

    driver = get_graph_driver()
    stored = {(r["id"], r["key"]): (r["c"], r["l"], r["r"]) for r in neo4j_traversal._read(driver, """
        MATCH (p:Contributor)-[e:CONTRIBUTED_TO]->(c:Component)
        RETURN p.contributor_id AS id, c.component_key AS key, e.commit_count AS c, e.lines_changed AS l, e.review_count AS r""")}
    counted = {(r["contributor_id"], r["key"]): (r["commit_count"], r["lines_changed"], r["review_count"])
               for r in neo4j_traversal._read(driver, neo4j_traversal.ACTIVITY_IN_PERIOD,
                                              key=None, id=None, since=None, until=None)}
    assert counted == stored
    for person in neo4j_traversal._read(driver, "MATCH (p:Contributor) RETURN p.contributor_id AS id, "
                                                "p.commit_count AS c, p.pr_count AS pr, p.review_count AS r"):
        [totals] = neo4j_traversal._read(driver, neo4j_traversal.PERSON_TOTALS_IN_PERIOD, id=person["id"],
                                         since=None, until=None)
        assert (totals["commit_count"], totals["pr_count"], totals["review_count"]) == \
            (person["c"] or 0, person["pr"] or 0, person["r"] or 0), person["id"]


# --- How the answer is told to use a time limit -------------------------------------------------

def test_the_answer_prompt_teaches_periods_and_never_mentioning_the_context():
    from app.llm.prompts.answer_generation import EXAMPLE_ANSWER, SYSTEM_PROMPT

    rules = " ".join(SYSTEM_PROMPT.split())  # the prompt wraps its lines
    assert "say the period in the answer" in rules and "answer for that period only" in rules
    assert "Expertise scores and first and last active dates cover all history" in rules
    assert "If nothing falls in the period, say so first" in rules
    assert 'Never mention "the context"' in rules
    assert "context" not in EXAMPLE_ANSWER.lower()  # the example it copies doesn't either
