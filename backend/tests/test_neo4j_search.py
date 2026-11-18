import os
from datetime import date, datetime, timezone

import pytest
from neo4j import READ_ACCESS
from neo4j.time import DateTime as Neo4jDateTime

from app.llm.embedding_provider import FakeEmbedder
from retrieval import neo4j_search, neo4j_traversal, traversal, vector_search
from retrieval.backend import retrieval_backend
from retrieval.components import component_keys
from retrieval.neo4j_search import EmbeddingModelMismatch, search_commits, search_prs, to_commit_hit, to_pr_hit
from retrieval.people import contributor_for

REPO = "presmihaylov/todocheck"
WHEN = datetime(2022, 2, 11, 12, 44, 49, tzinfo=timezone.utc)


def a_row(**overrides):
    row = {
        "sha": "b2701e29396f0bd38dc48cd5b5009d42d9597617", "repo": REPO,
        "message": "implement apitoken authentication method for JIRA issue tracker (#174)",
        "summary": None, "committed_at": Neo4jDateTime.from_native(WHEN), "additions": 130, "deletions": 39,
        "author_name": "Preslav Mihaylov", "author_email": "Someone@Example.com ",
        "embedding_model": "fake", "user_id": 7642330, "login": "presmihaylov", "user_name": "Pres Mihaylov",
        "user_type": "User", "paths": ["README.md", "issuetracker/internal/jira/jira.go", "config/auth.go"],
        "score": 0.802,
    }
    return row | overrides


# --- Mapping the team's graph onto the contract ----------------------------------------

def test_component_keys_put_root_files_in_root_and_deduplicate():
    paths = ["README.md", "config/a.go", "config/b.go", "issuetracker/x.go"]
    assert component_keys(REPO, paths) == [f"{REPO}:(root)", f"{REPO}:config", f"{REPO}:issuetracker"]


def test_linked_author_uses_github_id():
    ref = contributor_for(a_row())
    assert (ref.contributor_id, ref.display_name, ref.github_login, ref.is_bot) == \
        ("github:7642330", "Pres Mihaylov", "presmihaylov", False)


def test_linked_bot_is_flagged():
    assert contributor_for(a_row(login="dependabot[bot]", user_type="Bot")).is_bot


def test_unlinked_author_uses_normalized_email_and_git_name():
    ref = contributor_for(a_row(user_id=None, login=None, user_name=None, user_type=None))
    assert (ref.contributor_id, ref.display_name, ref.github_login) == \
        ("email:someone@example.com", "Preslav Mihaylov", None)


def test_unlinked_author_without_email_falls_back_to_name():
    ref = contributor_for(a_row(user_id=None, author_email=None))
    assert ref.contributor_id == "name:Preslav Mihaylov"


def test_row_becomes_commit_hit():
    hit = to_commit_hit(a_row())
    assert hit.sha.startswith("b2701e2") and hit.repo == REPO
    assert hit.committed_at == WHEN and hit.summary is None
    assert hit.file_keys == [f"{REPO}:README.md", f"{REPO}:config/auth.go",
                             f"{REPO}:issuetracker/internal/jira/jira.go"]
    assert hit.component_keys == [f"{REPO}:(root)", f"{REPO}:config", f"{REPO}:issuetracker"]
    assert (hit.additions, hit.deletions, hit.similarity) == (130, 39, 0.802)


def test_score_just_above_one_is_clamped():
    assert to_commit_hit(a_row(score=1.0000002)).similarity == 1.0


def test_incomplete_row_is_dropped():
    assert to_commit_hit(a_row(committed_at=None)) is None
    assert to_commit_hit(a_row(sha=None)) is None


# --- The search, with a pretend Neo4j --------------------------------------------------

class FakeRecord:
    def __init__(self, data):
        self._data = data

    def data(self):
        return self._data


class FakeTx:
    def __init__(self, driver):
        self.driver = driver

    def run(self, query, **params):
        self.driver.calls.append((query, params))
        return [FakeRecord(r) for r in self.driver.rows]


class FakeSession:
    def __init__(self, driver, kwargs):
        self.driver, self.kwargs = driver, kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_read(self, work):
        self.driver.access_modes.append(self.kwargs.get("default_access_mode"))
        return work(FakeTx(self.driver))


class FakeDriver:
    def __init__(self, rows):
        self.rows, self.calls, self.access_modes = rows, [], []

    def session(self, **kwargs):
        return FakeSession(self, kwargs)


def search(rows, **kwargs):
    driver = FakeDriver(rows)
    hits = search_commits(kwargs.pop("topic", "Jira authentication"), driver=driver,
                          embedder=FakeEmbedder(dimensions=4), **kwargs)
    return hits, driver


def test_search_sends_the_vector_and_reads_only():
    hits, driver = search([a_row()])
    [(query, params)] = driver.calls
    assert query.startswith("CYPHER 25")
    assert "SEARCH c IN (VECTOR INDEX commit_embedding FOR $vector LIMIT $k) SCORE AS score" in query
    assert "count { (c)-[:PARENT]->() } <= 1" in query          # merge commits skipped
    assert len(params["vector"]) == 4 and params["repo"] is None
    assert params["k"] == 40                                      # limit 10, over-fetched 4x
    assert driver.access_modes == [READ_ACCESS]
    assert [h.sha[:7] for h in hits] == ["b2701e2"]


def test_repo_filter_is_passed_to_the_query():
    _, driver = search([a_row()], repo=REPO)
    assert driver.calls[0][1]["repo"] == REPO


@pytest.mark.parametrize("component", ["issuetracker", "issuetracker/", f"{REPO}:issuetracker"])
def test_component_filter_keeps_commits_touching_that_folder(component):
    rows = [a_row(sha="a" * 40, paths=["config/x.go"]), a_row(sha="b" * 40, paths=["issuetracker/y.go"])]
    hits, driver = search(rows, component=component)
    assert [h.sha[0] for h in hits] == ["b"]
    if ":" in component:
        assert driver.calls[0][1]["repo"] == REPO


def test_limit_is_applied_after_filtering():
    rows = [a_row(sha=c * 40, score=0.9 - i / 100) for i, c in enumerate("abcdef")]
    hits, driver = search(rows, limit=2)
    assert [h.sha[0] for h in hits] == ["a", "b"]
    assert driver.calls[0][1]["k"] == 20                          # at least 20 candidates


def test_model_mismatch_is_an_error():
    with pytest.raises(EmbeddingModelMismatch, match="openai/text-embedding-3-small"):
        search([a_row(embedding_model="openai/text-embedding-3-small")])


def test_a_time_limit_scores_every_commit_and_keeps_clear_matches_in_the_period():
    hits, driver = search([a_row()], since=date(2026, 5, 12))
    [(query, params)] = driver.calls
    assert "VECTOR INDEX" not in query                    # the index only finds the closest from all history
    assert "vector.similarity.cosine(c.embedding, $vector)" in query
    assert "(best + typical) / 2 AS bar" in query and "WHERE score >= bar" in query
    assert "count { (c)-[:PARENT]->() } <= 1" in query    # merge commits still skipped
    assert params["since"] == datetime(2026, 5, 12, tzinfo=timezone.utc) and params["until"] is None
    assert driver.access_modes == [READ_ACCESS]
    assert [h.sha[:7] for h in hits] == ["b2701e2"]


def test_without_a_time_limit_the_vector_index_is_used():
    _, driver = search([a_row()])
    assert "VECTOR INDEX commit_embedding" in driver.calls[0][0] and "since" not in driver.calls[0][1]


def test_empty_topic_never_queries():
    hits, driver = search([a_row()], topic="   ")
    assert hits == [] and driver.calls == []


# --- Pull request search ------------------------------------------------------------------

OPENED = datetime(2022, 2, 9, 9, 0, tzinfo=timezone.utc)


def a_review(state, when, **overrides):
    review = {"user_id": 1, "login": "mehdy", "user_name": None, "user_type": "User", "state": state,
              "submitted_at": Neo4jDateTime.from_native(when)}
    return review | overrides


def a_pr_row(**overrides):
    row = {
        "repo": REPO, "number": 174, "title": "implement apitoken authentication method for JIRA issue tracker",
        "summary": "Adds API token authentication for the JIRA issue tracker.",
        "created_at": Neo4jDateTime.from_native(OPENED), "merged_at": Neo4jDateTime.from_native(WHEN),
        "embedding_model": "fake", "user_id": 7642330, "login": "presmihaylov", "user_name": "Pres Mihaylov",
        "user_type": "User",
        "reviews": [a_review("COMMENTED", OPENED), a_review("APPROVED", WHEN)],
        "shas": ["b2701e29396f0bd38dc48cd5b5009d42d9597617"],
        "paths": ["issuetracker/internal/jira/jira.go", "README.md"],
        "score": 0.743,
    }
    return row | overrides


def search_pull_requests(rows, **kwargs):
    driver = FakeDriver(rows)
    hits = search_prs(kwargs.pop("topic", "Jira authentication"), driver=driver,
                      embedder=FakeEmbedder(dimensions=4), **kwargs)
    return hits, driver


def test_row_becomes_pull_request_hit():
    hit = to_pr_hit(a_pr_row())
    assert (hit.pr_key, hit.number, hit.similarity) == (f"{REPO}#174", 174, 0.743)
    assert (hit.created_at, hit.merged_at) == (OPENED, WHEN)
    assert hit.summary.startswith("Adds API token") and hit.author.contributor_id == "github:7642330"
    assert [(r.github_login, r.state, r.submitted_at) for r in hit.reviewers] == \
        [("mehdy", "COMMENTED", OPENED), ("mehdy", "APPROVED", WHEN)]
    assert hit.commit_shas == ["b2701e29396f0bd38dc48cd5b5009d42d9597617"]
    assert hit.component_keys == [f"{REPO}:(root)", f"{REPO}:issuetracker"]


def test_a_pull_request_that_was_not_merged_has_no_commits_or_components():
    hit = to_pr_hit(a_pr_row(merged_at=None, shas=[], paths=[], reviews=[]))
    assert hit.merged_at is None and hit.commit_shas == [] and hit.component_keys == [] and hit.reviewers == []


def test_reviews_without_an_account_or_with_an_unknown_state_are_dropped():
    reviews = [a_review("APPROVED", WHEN, user_id=None), a_review("PENDING", WHEN), a_review("DISMISSED", WHEN)]
    assert [r.state for r in to_pr_hit(a_pr_row(reviews=reviews)).reviewers] == ["DISMISSED"]


def test_incomplete_pull_request_row_is_dropped():
    assert to_pr_hit(a_pr_row(number=None)) is None
    assert to_pr_hit(a_pr_row(created_at=None)) is None


def test_pull_request_search_uses_its_index_and_leaves_out_the_authors_own_replies_and_bots():
    hits, driver = search_pull_requests([a_pr_row()])
    [(query, params)] = driver.calls
    assert query.startswith("CYPHER 25")
    assert "SEARCH p IN (VECTOR INDEX pull_request_embedding FOR $vector LIMIT $k) SCORE AS score" in query
    assert "(a IS NULL OR v <> a)" in query                              # the author's own replies
    assert "coalesce(v.type, 'User') <> 'Bot'" in query and "ENDS WITH '[bot]'" in query
    assert "type(link) IN ['MERGED_AS', 'INCLUDES']" in query and "count { (c)-[:PARENT]->() } <= 1" in query
    assert params["k"] == 40 and driver.access_modes == [READ_ACCESS]
    assert [h.number for h in hits] == [174]


def test_pull_request_search_inside_a_time_limit_uses_the_topics_bar_and_the_opening_date():
    _, driver = search_pull_requests([a_pr_row()], since=date(2022, 1, 1), until=date(2023, 1, 1))
    [(query, params)] = driver.calls
    assert "VECTOR INDEX" not in query and "vector.similarity.cosine(p.embedding, $vector)" in query
    assert "(best + typical) / 2 AS bar" in query and "p.created_at >= $since" in query
    assert (params["since"], params["until"]) == (datetime(2022, 1, 1, tzinfo=timezone.utc),
                                                  datetime(2023, 1, 1, tzinfo=timezone.utc))


def test_pull_request_component_filter_drops_other_folders_and_unmerged_ones():
    rows = [a_pr_row(number=1, paths=["config/x.go"]), a_pr_row(number=2),
            a_pr_row(number=3, merged_at=None, shas=[], paths=[])]
    hits, _ = search_pull_requests(rows, component="issuetracker")
    assert [h.number for h in hits] == [2]
    hits, _ = search_pull_requests(rows)
    assert [h.number for h in hits] == [1, 2, 3]               # without a component, unmerged ones stay


def test_pull_request_model_mismatch_is_an_error():
    with pytest.raises(EmbeddingModelMismatch, match="Pull requests were embedded with"):
        search_pull_requests([a_pr_row(embedding_model="openai/text-embedding-3-small")])


def test_pull_request_search_with_an_empty_topic_never_queries():
    hits, driver = search_pull_requests([a_pr_row()], topic=" ")
    assert hits == [] and driver.calls == []


# --- The switch between fake and real data ----------------------------------------------

def test_default_backend_is_the_fake_repo(monkeypatch):
    monkeypatch.delenv("RETRIEVAL_BACKEND", raising=False)
    assert retrieval_backend() == "stub"
    assert vector_search.search_commits_by_topic("caching")[0].repo == "acme/shop"


def test_neo4j_backend_routes_search_and_lookups_to_the_graph(monkeypatch):
    monkeypatch.setenv("RETRIEVAL_BACKEND", "neo4j")
    calls = []
    monkeypatch.setattr(neo4j_search, "search_commits",
                        lambda topic, repo=None, component=None, limit=10, since=None, until=None,
                        repos=None:
                        calls.append((topic, repo, component, limit, since, until)) or [])
    pr_calls = []
    monkeypatch.setattr(neo4j_search, "search_prs",
                        lambda topic, repo=None, component=None, limit=10, since=None, until=None,
                        repos=None:
                        pr_calls.append((topic, repo, component, limit, since, until)) or [])
    monkeypatch.setattr(neo4j_traversal, "resolve_component_key",
                        lambda component, repo=None, repos=None:
                        f"{REPO}:cache" if component == "the cache module" else None)
    monkeypatch.setattr(neo4j_traversal, "get_experts_for_component", lambda component, limit=5: ["expert", component, limit])
    monkeypatch.setattr(neo4j_traversal, "get_component_contributors",
                        lambda component, since=None, until=None: ["contributor", component, since, until])
    monkeypatch.setattr(neo4j_traversal, "get_contributor_activity",
                        lambda name, since=None, until=None: ["profile", name, since, until])

    # the search's component filter is matched like the lookups ("the cache module" -> its key)
    assert vector_search.search_commits_by_topic("caching", component="the cache module", limit=3) == []
    assert vector_search.search_commits_by_topic("caching", component="nothing like it") == []
    assert vector_search.search_commits_by_topic("caching", since=date(2026, 5, 1), until=date(2026, 6, 1)) == []
    assert calls == [("caching", None, f"{REPO}:cache", 3, None, None), ("caching", None, "nothing like it", 10, None, None),
                     ("caching", None, None, 10, date(2026, 5, 1), date(2026, 6, 1))]  # the time limit reaches Neo4j
    # pull request search gets the same component matching and time limit
    assert vector_search.search_prs_by_topic("caching", component="the cache module", until=date(2026, 6, 1)) == []
    assert pr_calls == [("caching", None, f"{REPO}:cache", 10, None, date(2026, 6, 1))]
    assert traversal.get_experts_for_component("cache") == ["expert", "cache", 5]
    assert traversal.get_component_contributors("cache") == ["contributor", "cache", None, None]
    assert traversal.get_contributor_activity("ada") == ["profile", "ada", None, None]
    # a time limit reaches the Neo4j lookups
    assert traversal.get_component_contributors("cache", since=date(2026, 1, 1)) == ["contributor", "cache", date(2026, 1, 1), None]
    assert traversal.get_contributor_activity("ada", until=date(2026, 1, 1)) == ["profile", "ada", None, date(2026, 1, 1)]


def test_unknown_backend_is_rejected(monkeypatch):
    monkeypatch.setenv("RETRIEVAL_BACKEND", "mysql")
    with pytest.raises(ValueError, match="RETRIEVAL_BACKEND"):
        retrieval_backend()


# --- Optional: a real search of the local todocheck graph (tiny OpenRouter cost) ------------

@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1" or os.environ.get("RUN_LIVE_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and OpenRouter; set RUN_NEO4J_TESTS=1 and RUN_LIVE_TESTS=1")
def test_live_search_of_the_todocheck_graph(local_env, monkeypatch):
    from app.llm.embedding_provider import get_embedder
    from retrieval.backend import get_graph_driver

    hits = search_commits("Jira API token authentication", limit=3,
                          driver=get_graph_driver(), embedder=get_embedder("openrouter"))
    assert any("apitoken" in h.message for h in hits)
    assert all(h.repo == REPO and 0 < h.similarity <= 1 for h in hits)
    assert any(f"{REPO}:issuetracker" in h.component_keys for h in hits)


@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1" or os.environ.get("RUN_LIVE_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and OpenRouter; set RUN_NEO4J_TESTS=1 and RUN_LIVE_TESTS=1")
def test_live_search_inside_a_time_limit(local_env, monkeypatch):
    from app.llm.embedding_provider import get_embedder
    from retrieval.backend import get_graph_driver

    driver, embedder = get_graph_driver(), get_embedder("openrouter")
    # todocheck's Jira work is from 2021-2022; its only commits since 2026 are README sponsor banners,
    # which must not count as matching just because they are the closest in that period.
    assert search_commits("Jira authentication", since=date(2026, 1, 1), driver=driver, embedder=embedder) == []
    hits = search_commits("Jira authentication", since=date(2022, 1, 1), until=date(2023, 1, 1),
                          driver=driver, embedder=embedder)
    assert hits and all(h.committed_at.year == 2022 for h in hits)
    assert any("jira" in (h.summary or h.message).lower() for h in hits)


@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1" or os.environ.get("RUN_LIVE_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and OpenRouter; set RUN_NEO4J_TESTS=1 and RUN_LIVE_TESTS=1")
def test_live_pull_request_search(local_env, monkeypatch):
    from app.llm.embedding_provider import get_embedder
    from retrieval.backend import get_graph_driver

    hits = search_prs("Jira authentication", limit=3, driver=get_graph_driver(), embedder=get_embedder("openrouter"))
    assert {h.number for h in hits} == {174, 176, 198}
    assert all(h.repo == REPO and 0 < h.similarity <= 1 and h.summary for h in hits)
    jira = next(h for h in hits if h.number == 174)
    assert jira.author.github_login == "presmihaylov"
    # Pres's own replies on #174 are recorded as reviews; only mehdy reviewed it
    assert {r.github_login for r in jira.reviewers} == {"mehdy"}
    assert f"{REPO}:issuetracker" in jira.component_keys and jira.commit_shas


@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1" or os.environ.get("RUN_LIVE_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and OpenRouter; set RUN_NEO4J_TESTS=1 and RUN_LIVE_TESTS=1")
def test_live_pull_request_search_inside_a_time_limit(local_env, monkeypatch):
    from app.llm.embedding_provider import get_embedder
    from retrieval.backend import get_graph_driver

    driver, embedder = get_graph_driver(), get_embedder("openrouter")
    recent = search_prs("Jira authentication", since=date(2026, 1, 1), driver=driver, embedder=embedder)
    assert all(h.created_at.year >= 2026 for h in recent) and not {174, 176, 198} & {h.number for h in recent}
    hits = search_prs("Jira authentication", since=date(2022, 1, 1), until=date(2023, 1, 1),
                      driver=driver, embedder=embedder)
    assert hits and all(h.created_at.year == 2022 for h in hits)
    assert {174, 198} <= {h.number for h in hits}


def test_a_missing_vector_index_answers_nothing_instead_of_failing():
    """#22 added a pull-request index; a graph built before it must not sink every question."""
    from neo4j.exceptions import ClientError

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_read(self, work):
            raise ClientError("22N69: The index 'pull_request_embedding' does not exist.")

    class Driver:
        def session(self, default_access_mode=None):
            return Session()

    assert neo4j_search.search_prs("login page", driver=Driver(), embedder=FakeEmbedder()) == []


def test_the_pull_request_search_keeps_to_the_selected_repositories():
    from retrieval import vector_search

    seen = {}
    import pytest

    monkey = pytest.MonkeyPatch()
    monkey.setattr(vector_search, "use_neo4j", lambda: True)
    monkey.setattr(neo4j_search, "search_prs",
                   lambda topic, **kwargs: seen.update(kwargs) or [])
    try:
        vector_search.search_prs_by_topic("login", repos=["acme/shop"])
    finally:
        monkey.undo()

    assert seen["repos"] == ["acme/shop"]
