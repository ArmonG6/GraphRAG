import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ingestion import expertise as ex
from retrieval.components import ROOT, component_keys, component_name, is_test_component
from retrieval.models import ContributorRef

NEWEST = datetime(2026, 6, 13, tzinfo=timezone.utc)
REPO = "acme/shop"
CHECKER, ROOT_KEY, CONFIG = f"{REPO}:checker", f"{REPO}:{ROOT}", f"{REPO}:config"

ADA = ContributorRef(contributor_id="github:1", display_name="Ada Park", github_login="ada")
SAM = ContributorRef(contributor_id="github:2", display_name="Sam Lee", github_login="sam")
BOT = ContributorRef(contributor_id="github:3", display_name="dependabot[bot]", github_login="dependabot[bot]", is_bot=True)


def work(person, *, lines=10, category="feature", days_ago=0, component=CHECKER):
    return ex.CommitWork(person, component, lines, category, NEWEST - timedelta(days=days_ago))


def scores(work_items, reviews=()):
    return {(e.component, e.person.contributor_id): e for e in ex.score(work_items, reviews, NEWEST)}


# --- Components ------------------------------------------------------------------------

@pytest.mark.parametrize("path, expected", [
    ("issuetracker/internal/jira/jira.go", "issuetracker"),
    ("checker/checker.go", "checker"),
    ("README.md", ROOT),
    ("main.go", ROOT),
    ("checker\\checker.go", "checker"),  # paths ingested on Windows before the fix
])
def test_component_name(path, expected):
    assert component_name(path) == expected


def test_component_keys_are_sorted_and_listed_once():
    assert component_keys(REPO, ["checker/a.go", "checker/b.go", "README.md"]) == [ROOT_KEY, CHECKER]


def test_test_folders_are_flagged():
    assert is_test_component("testing") and is_test_component("Tests")
    assert not is_test_component("checker")


# --- The weights -----------------------------------------------------------------------

def test_kind_weight():
    assert ex.kind_weight("feature") == ex.kind_weight("bugfix") == 1.0
    assert ex.kind_weight("Docs") == 0.3
    assert ex.kind_weight(None) == ex.kind_weight("something-new") == ex.UNKNOWN_KIND_WEIGHT


def test_recency_halves_every_3_years_counted_from_the_newest_commit():
    assert ex.HALF_LIFE_DAYS == pytest.approx(3 * 365.25)
    assert ex.recency_weight(NEWEST, NEWEST) == 1.0
    assert ex.recency_weight(NEWEST - timedelta(days=ex.HALF_LIFE_DAYS), NEWEST) == pytest.approx(0.5)
    assert ex.recency_weight(NEWEST - timedelta(days=2 * ex.HALF_LIFE_DAYS), NEWEST) == pytest.approx(0.25)
    assert ex.recency_weight(NEWEST + timedelta(days=30), NEWEST) == 1.0


def test_size_grows_with_the_log_of_the_lines():
    assert [ex.size_weight(n) for n in (0, 9, 99, 999)] == pytest.approx([1.0, 2.0, 3.0, 4.0])


# --- Scoring ---------------------------------------------------------------------------

def test_shares_in_a_component_add_up_and_more_work_scores_higher():
    s = scores([work(ADA), work(ADA), work(ADA), work(SAM, category="docs"), work(SAM, category="docs")])
    ada, sam = s[(CHECKER, "github:1")], s[(CHECKER, "github:2")]
    assert ada.score > sam.score
    assert ada.score + sam.score == pytest.approx(1.0)
    assert (ada.commits, ada.lines, sam.commits) == (3, 30, 2)


def test_recent_work_counts_more():
    s = scores([work(ADA), work(SAM, days_ago=2 * ex.HALF_LIFE_DAYS)])
    assert s[(CHECKER, "github:1")].weight / s[(CHECKER, "github:2")].weight == pytest.approx(4.0)


def test_a_big_change_counts_more_but_not_in_proportion():
    s = scores([work(ADA, lines=999), work(SAM, lines=0)])
    assert s[(CHECKER, "github:1")].weight / s[(CHECKER, "github:2")].weight == pytest.approx(4.0)


def test_people_need_two_commits_to_be_listed_but_their_work_still_counts():
    s = scores([work(ADA), work(SAM), work(SAM)])
    ada, sam = s[(CHECKER, "github:1")], s[(CHECKER, "github:2")]
    assert not ada.is_expert and sam.is_expert
    assert sam.score == pytest.approx(2 / 3)


def test_experts_also_need_a_tenth_of_the_work():
    s = scores([work(ADA, lines=999) for _ in range(10)] + [work(SAM, lines=0), work(SAM, lines=0)])
    sam = s[(CHECKER, "github:2")]
    assert sam.commits == 2 and sam.score < ex.MIN_SHARE  # 2 small commits against 10 big ones
    assert not sam.is_expert and s[(CHECKER, "github:1")].is_expert


def test_a_review_counts_once_in_each_component_the_pull_request_changed():
    review = ex.Review(SAM, frozenset({CHECKER, CONFIG}), NEWEST)
    s = scores([work(ADA, lines=0)], [review])
    for component in (CHECKER, CONFIG):
        sam = s[(component, "github:2")]
        assert (sam.reviews, sam.commits, sam.weight) == (1, 0, ex.REVIEW_WEIGHT)
        assert not sam.is_expert
    assert s[(CHECKER, "github:1")].score == pytest.approx(2 / 3)  # Ada's 1.0 against Sam's 0.5


def test_bots_are_left_out():
    s = scores([work(BOT), work(BOT), work(ADA)], [ex.Review(BOT, frozenset({CHECKER}), NEWEST)])
    assert list(s) == [(CHECKER, "github:1")]
    assert s[(CHECKER, "github:1")].score == 1.0


def test_last_active_is_the_latest_commit_or_review():
    s = scores([work(ADA, days_ago=100), work(ADA, days_ago=10)], [ex.Review(ADA, frozenset({CHECKER}), NEWEST)])
    assert s[(CHECKER, "github:1")].last_active == NEWEST


# --- From database rows ----------------------------------------------------------------

def file_row(commit_id, path, additions, deletions, **author):
    row = {"commit_id": commit_id, "path": path, "additions": additions, "deletions": deletions,
           "committed_at": NEWEST, "llm_data": json.dumps({"category": "bugfix"}),
           "user_id": None, "login": None, "user_name": None, "user_type": None,
           "author_name": "Sam Lee", "author_email": "sam@example.com"}
    return row | author


def test_a_commit_counts_once_per_component_with_its_lines_added_up():
    rows = [file_row(1, "checker/a.go", 5, 5, user_id=1, login="ada", user_name="Ada Park", user_type="User"),
            file_row(1, "checker/b.go", 1, 1, user_id=1, login="ada", user_name="Ada Park", user_type="User"),
            file_row(1, "README.md", 2, 0, user_id=1, login="ada", user_name="Ada Park", user_type="User"),
            file_row(2, "config/c.go", 3, 0, llm_data="not json")]
    by_component = {(w.component, w.person.contributor_id): w for w in ex.commit_work(rows, REPO)}
    assert set(by_component) == {(CHECKER, "github:1"), (ROOT_KEY, "github:1"), (CONFIG, "email:sam@example.com")}
    assert by_component[(CHECKER, "github:1")].lines == 12
    assert by_component[(CHECKER, "github:1")].category == "bugfix"
    unlinked = by_component[(CONFIG, "email:sam@example.com")]  # an author with no GitHub account still counts
    assert (unlinked.person.display_name, unlinked.category) == ("Sam Lee", None)


def test_reviews_get_the_components_their_pull_request_changed():
    reviewer = {"user_id": 2, "login": "sam", "user_name": "Sam Lee", "user_type": "User", "at": NEWEST}
    rows = [reviewer | {"pull_request_id": 7}, reviewer | {"pull_request_id": 8}]
    reviews, skipped = ex.pr_reviews(rows, {7: ["checker/a.go", "README.md"]}, REPO)
    assert [(r.person.contributor_id, r.components) for r in reviews] == [("github:2", frozenset({CHECKER, ROOT_KEY}))]
    assert skipped == 1  # pull request 8's changes aren't in the database


def test_the_report_lists_experts_and_says_when_there_are_none():
    data = ex.RepoData(REPO, NEWEST, 3, [work(ADA), work(ADA), work(SAM, component=CONFIG)], [], 0)
    lines = []
    ex.report(data, ex.score(data.work, data.reviews, NEWEST), out=lines.append)
    text = "\n".join(lines)
    assert "checker  (2 commits, 1 person)" in text and "1. Ada Park (ada)" in text and "100%" in text
    assert "config  (1 commit, 1 person)\n   no one with 2+ commits and 10%+ of the work here" in text


# --- Against Postgres ------------------------------------------------------------------

SCHEMA = Path(__file__).resolve().parents[1] / "ingestion" / "schema.sql"


@pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1" or not os.environ.get("PG_DSN"),
                    reason="needs Postgres; set RUN_DB_TESTS=1 and PG_DSN (a throwaway database is used)")
def test_loading_from_a_throwaway_postgres_database():
    import psycopg
    from psycopg.rows import dict_row

    base, scratch = os.environ["PG_DSN"].rsplit("/", 1)[0], "rag_db_expertise_test"
    with psycopg.connect(base + "/postgres", autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
        admin.execute(f"CREATE DATABASE {scratch}")
    try:
        with psycopg.connect(f"{base}/{scratch}", autocommit=True, row_factory=dict_row) as conn:
            conn.execute(SCHEMA.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO users (id, login, name) VALUES (1, 'owner', NULL), (10, 'ada', 'Ada Park'), (11, 'sam', 'Sam Lee')")
            conn.execute("INSERT INTO repositories (id, owner_id, name, full_name) VALUES (1, 1, 'shop', 'acme/shop')")
            sha = {name: f"{i:040x}" for i, name in enumerate(["ada", "merge", "sam_squash"], 1)}
            conn.execute("""INSERT INTO commits (id, repository_id, sha, message, author_id, committed_at, llm_data) OVERRIDING SYSTEM VALUE VALUES
                (1, 1, %(ada)s, 'ada work', 10, '2026-01-01', '{"category": "feature"}'),
                (2, 1, %(merge)s, 'merge', 10, '2026-02-01', NULL),
                (3, 1, %(sam_squash)s, 'sam work (#100)', 11, '2026-03-01', '{"category": "bugfix"}')""", sha)
            conn.execute("INSERT INTO commit_parents (commit_id, parent_sha, position) VALUES (2, %s, 0), (2, %s, 1)",
                         (sha["ada"], sha["sam_squash"]))
            conn.execute("INSERT INTO files (id, repository_id, path) OVERRIDING SYSTEM VALUE VALUES (1, 1, 'checker/a.go'), (2, 1, 'README.md')")
            conn.execute("""INSERT INTO commit_files (commit_id, file_id, status, additions, deletions) VALUES
                (1, 1, 'modified', 10, 2), (2, 1, 'modified', 10, 2), (3, 2, 'modified', 4, 0)""")
            conn.execute("""INSERT INTO pull_requests (id, repository_id, number, title, state, author_id, created_at, merge_commit_sha) VALUES
                (100, 1, 100, 'Sam''s change', 'closed', 11, '2026-02-20', %s),
                (101, 1, 101, 'Ada''s unmerged idea', 'closed', 10, '2026-02-25', NULL)""", (sha["sam_squash"],))
            conn.execute("""INSERT INTO pull_request_reviews (id, pull_request_id, reviewer_id, state, submitted_at) VALUES
                (1, 100, 10, 'CHANGES_REQUESTED', '2026-02-21'),
                (2, 100, 10, 'APPROVED', '2026-02-22'),
                (3, 100, 11, 'COMMENTED', '2026-02-23'),
                (4, 101, 11, 'APPROVED', '2026-02-26')""")

            data = ex.load(conn, 1, "acme/shop")

        assert data.commits == 3 and data.newest == datetime(2026, 3, 1, tzinfo=data.newest.tzinfo)
        # the merge commit is skipped: its change is Ada's commit again
        assert sorted((w.component, w.person.contributor_id, w.lines) for w in data.work) == [
            (ROOT_KEY, "github:11", 4), (CHECKER, "github:10", 12)]
        # Ada's two review rounds on Sam's pull request count once, as of her latest; Sam's reply on
        # his own pull request isn't a review; Sam's review of #101 is skipped, its changes aren't stored
        assert [(r.person.contributor_id, r.components, r.at.date().isoformat()) for r in data.reviews] == [
            ("github:10", frozenset({ROOT_KEY}), "2026-02-22")]
        assert data.reviews_skipped == 1
    finally:
        with psycopg.connect(base + "/postgres", autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {scratch}")
