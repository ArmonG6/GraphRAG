import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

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


def test_bots_are_counted_as_contributors_but_never_scored():
    s = scores([work(BOT), work(BOT), work(ADA)], [ex.Review(BOT, frozenset({CHECKER}), NEWEST)])
    bot, ada = s[(CHECKER, "github:3")], s[(CHECKER, "github:1")]
    assert (bot.commits, bot.reviews, bot.weight, bot.score, bot.is_expert) == (2, 1, 0.0, 0.0, False)
    assert ada.score == 1.0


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


# --- Writing to Neo4j ------------------------------------------------------------------

KIM = ContributorRef(contributor_id="email:kim@example.com", display_name="Kim")  # no GitHub account


def repo_data():
    return ex.RepoData(
        REPO, NEWEST, 4, [work(ADA), work(ADA), work(SAM, component=CONFIG), work(KIM, component=ROOT_KEY)], [], 0,
        repo_id=42, files=[(1, "checker/a.go"), (2, "config/c.go"), (3, "README.md"), (4, "testing/t.go")],
        unlinked=[(9, KIM)])


def test_graph_rows():
    data = repo_data()
    rows = ex.graph_rows(data, ex.score(data.work, data.reviews, NEWEST))
    assert [(c["name"], c["is_test"]) for c in rows.components] == [
        (ROOT, False), ("checker", False), ("config", False), ("testing", True)]
    assert rows.files[0] == {"file_id": 1, "key": CHECKER} and rows.files[2] == {"file_id": 3, "key": ROOT_KEY}
    assert [(u["user_id"], u["contributor_id"], u["login"]) for u in rows.users] == [(1, "github:1", "ada"), (2, "github:2", "sam")]
    assert rows.authors == [{"contributor_id": "email:kim@example.com", "name": "Kim", "is_bot": False}]
    assert rows.authored == [{"contributor_id": "email:kim@example.com", "commit_id": 9}]
    assert len(rows.contributed) == 3  # everyone with any activity, with their share
    assert {(c["contributor_id"], c["score"]) for c in rows.contributed} == {
        ("github:1", 1.0), ("github:2", 1.0), ("email:kim@example.com", 1.0)}
    assert [(e["contributor_id"], e["key"], e["score"], e["commit_count"], e["last_active"]) for e in rows.experts] == [
        ("github:1", CHECKER, 1.0, 2, NEWEST)]  # Sam and Kim have one commit each


def test_dates_go_to_neo4j_in_utc():
    # Postgres returns dates in its own time zone; the Neo4j driver crashes Python on named ones.
    new_york = ZoneInfo("America/New_York")
    data = ex.RepoData(REPO, NEWEST, 2, [work(ADA), work(ADA)], [], 0, repo_id=42)
    data.work[:] = [ex.CommitWork(ADA, CHECKER, 10, "feature", NEWEST.astimezone(new_york))] * 2
    expert = ex.graph_rows(data, ex.score(data.work, [], NEWEST)).experts[0]
    assert expert["last_active"] == NEWEST and expert["last_active"].tzinfo is timezone.utc


class FakeTx:
    """Stands in for a Neo4j write transaction: records each query, and 'creates' one item per row."""

    def __init__(self, repo_in_graph=True):
        self.calls = []
        self.repo_in_graph = repo_in_graph

    def run(self, query, params):
        self.calls.append((" ".join(query.split()), params))
        rows = next((value for value in params.values() if isinstance(value, list)), [])
        counters = SimpleNamespace(nodes_created=len(rows), relationships_created=len(rows),
                                   nodes_deleted=0, relationships_deleted=0)
        return SimpleNamespace(single=lambda: {"n": int(self.repo_in_graph)},
                               consume=lambda: SimpleNamespace(counters=counters))


def test_write_repo_replaces_the_repository_in_one_transaction():
    data = repo_data()
    rows = ex.graph_rows(data, ex.score(data.work, data.reviews, NEWEST))
    tx = FakeTx()

    done = ex.write_repo(tx, data, rows)

    queries = [query for query, _ in tx.calls]
    assert queries[0] == "MATCH (r:Repository {pg_id: $repo_id}) RETURN count(r) AS n"
    assert queries[1] == "MATCH (c:Component {repo: $repo}) DETACH DELETE c"  # the old run goes first
    assert queries[-1] == "MATCH (a:Author) WHERE NOT EXISTS { (a)--() } DELETE a"
    assert all((params["repo"], params["repo_id"]) == (REPO, 42) for _, params in tx.calls[1:])
    assert (done["components"], done["file links"], done["author links"], done["EXPERT_IN"]) == (4, 4, 1, 1)
    assert ex.describe_write(rows, done).startswith("4 components (replacing 0), 4 of 4 files linked, 1 author")
    assert "Not in Neo4j yet" in ex.describe_write(rows, done | {"file links": 3})


def test_write_repo_stops_before_writing_when_the_repository_is_not_in_neo4j():
    data = repo_data()
    tx = FakeTx(repo_in_graph=False)
    with pytest.raises(LookupError, match="run the graph loader"):
        ex.write_repo(tx, data, ex.graph_rows(data, []))
    assert len(tx.calls) == 1


# --- Each person's totals ---------------------------------------------------------------

def person_row(at_days_ago, **who):
    return {"user_id": None, "login": None, "user_name": None, "user_type": None, "author_name": None,
            "author_email": None, "at": NEWEST - timedelta(days=at_days_ago)} | who


ADA_ROW = {"user_id": 1, "login": "ada", "user_name": "Ada Park", "user_type": "User"}
SAM_ROW = {"user_id": 2, "login": "sam", "user_name": None, "user_type": "User"}


def test_person_totals_add_up_commits_pull_requests_and_reviews():
    totals = ex.person_totals(
        commits=[person_row(10, **ADA_ROW), person_row(400, **ADA_ROW),
                 person_row(5, author_name="Kim", author_email="Kim@Example.com")],
        pull_requests=[person_row(20, **ADA_ROW)],
        reviews=[person_row(1, **SAM_ROW), person_row(3, **SAM_ROW)])
    by_id = {t.person.contributor_id: t for t in totals}
    ada, sam, kim = by_id["github:1"], by_id["github:2"], by_id["email:kim@example.com"]
    assert (ada.commits, ada.pull_requests, ada.reviews) == (2, 1, 0)
    assert (ada.first_active, ada.last_active) == (NEWEST - timedelta(days=400), NEWEST - timedelta(days=10))
    assert (sam.commits, sam.pull_requests, sam.reviews, sam.person.display_name) == (0, 0, 2, "sam")
    assert (kim.commits, kim.person.display_name) == (1, "Kim")


def test_person_rows_split_github_users_from_authors_and_send_dates_in_utc():
    new_york = ZoneInfo("America/New_York")
    totals = ex.person_totals([person_row(0, **ADA_ROW) | {"at": NEWEST.astimezone(new_york)},
                               person_row(0, author_name="Kim", author_email="kim@example.com")], [], [])
    rows = ex.person_rows(totals)
    [user], [author] = rows["users"], rows["authors"]
    assert (user["user_id"], user["login"], user["commit_count"], user["pr_count"]) == (1, "ada", 1, 0)
    assert user["last_active"] == NEWEST and user["last_active"].tzinfo is timezone.utc
    assert author["contributor_id"] == "email:kim@example.com" and "user_id" not in author


def test_write_people_merges_users_and_only_updates_existing_authors():
    tx = FakeTx()
    rows = {"users": [{"user_id": 1}], "authors": [{"contributor_id": "email:kim@example.com"}]}
    ex.write_people(tx, rows)
    (users_query, users_params), (authors_query, authors_params) = tx.calls
    assert users_query.startswith("UNWIND $users AS row MERGE (u:User {pg_id: row.user_id})")
    assert "SET u:Contributor" in users_query and users_params == {"users": rows["users"]}
    assert authors_query.startswith("UNWIND $authors AS row MATCH (a:Author")  # Authors exist through their commits
    assert authors_params == {"authors": rows["authors"]}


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
            # Sam's branch also had a "merge main into my branch" commit: the merge commit, which
            # touches checker. It must not count as part of what Sam's pull request changed.
            conn.execute("INSERT INTO pull_request_commits (pull_request_id, sha) VALUES (100, %s)", (sha["merge"],))
            conn.execute("""INSERT INTO pull_request_reviews (id, pull_request_id, reviewer_id, state, submitted_at) VALUES
                (1, 100, 10, 'CHANGES_REQUESTED', '2026-02-21'),
                (2, 100, 10, 'APPROVED', '2026-02-22'),
                (3, 100, 11, 'COMMENTED', '2026-02-23'),
                (4, 101, 11, 'APPROVED', '2026-02-26')""")

            data = ex.load(conn, 1, "acme/shop")
            totals = {t.person.contributor_id: t for t in ex.load_person_totals(conn)}

        assert data.commits == 3 and data.newest == datetime(2026, 3, 1, tzinfo=data.newest.tzinfo)
        # the merge commit is skipped: its change is Ada's commit again
        assert sorted((w.component, w.person.contributor_id, w.lines) for w in data.work) == [
            (ROOT_KEY, "github:11", 4), (CHECKER, "github:10", 12)]
        # Ada's two review rounds on Sam's pull request count once, as of her latest; Sam's reply on
        # his own pull request isn't a review; Sam's review of #101 is skipped, its changes aren't stored
        assert [(r.person.contributor_id, r.components, r.at.date().isoformat()) for r in data.reviews] == [
            ("github:10", frozenset({ROOT_KEY}), "2026-02-22")]
        assert data.reviews_skipped == 1
        # Totals: the merge commit isn't counted; Ada reviewed one pull request (in two rounds); Sam's
        # reply on his own pull request isn't a review, his review of Ada's #101 is
        ada, sam = totals["github:10"], totals["github:11"]
        assert (ada.commits, ada.pull_requests, ada.reviews) == (1, 1, 1)
        assert (sam.commits, sam.pull_requests, sam.reviews) == (1, 1, 1)
    finally:
        with psycopg.connect(base + "/postgres", autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {scratch}")


class FakeWriteDriver:
    """A Neo4j driver whose write transactions run the given function, with "a/missing" not in the graph."""

    def __init__(self):
        self.written = []

    def session(self):
        driver = self

        class Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute_write(self, work, *args):
                if work is ex.write_repo and args[0].repo == "a/missing":
                    raise LookupError("a/missing isn't in Neo4j yet; run the graph loader (sync_github_graph.py) first.")
                driver.written.append(args[0].repo if work is ex.write_repo else "people")
                return {name: 0 for name, *_ in ex.WRITES}

        return Session()


def test_a_repository_missing_from_neo4j_does_not_stop_the_others_or_the_totals():
    scored = [(ex.RepoData(repo, NEWEST, 0, [], [], 0), []) for repo in ("a/missing", "b/present")]
    driver, out, err = FakeWriteDriver(), [], []
    failed = ex.write_all(driver, scored, {"users": [], "authors": []}, out=out.append, err=err.append)
    assert failed == ["a/missing"]
    assert driver.written == ["b/present", "people"]
    assert "run the graph loader" in err[0] and out[0].startswith("b/present: wrote ")
