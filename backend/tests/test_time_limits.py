"""Time limits on topic searches: "Who worked on the cache since September?" (Route A).

The made-up acme/shop repository (retrieval/stub_data.py) has three cache commits:
fc8091d (3 Aug 2026), 270f7ff (10 Aug) and 097f9ba (2 Sep), and one cache pull request,
#12 (3 Aug). "Today" is fixed at 11 Nov 2026, so the expected dates never change.
"""

from datetime import date, datetime, timezone

from app.llm.chain import build_pipeline, retrieve_topical
from app.llm.context_assembly import assemble_context
from app.llm.llm_output_schemas import QueryPlan
from app.llm.llm_provider import FakeChatModel
from app.llm.progress import stream_question
from retrieval import stub_data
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
    dated, prs, fallback = update["tool_calls"][:3]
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
        "search_commits_by_topic", "search_prs_by_topic", "search_commits_by_topic"]  # the fallback was tried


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
