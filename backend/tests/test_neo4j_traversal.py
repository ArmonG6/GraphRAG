import os
from datetime import datetime, timezone

import pytest
from neo4j import READ_ACCESS
from neo4j.time import DateTime as Neo4jDateTime

from retrieval import neo4j_traversal as nt
from retrieval.components import ROOT, match_component

REPO = "presmihaylov/todocheck"
NAMES = [ROOT, ".github", "checker", "ci-scripts", "config", "issuetracker", "matchers", "testing"]
WHEN = datetime(2025, 8, 2, 10, 0, tzinfo=timezone.utc)


# --- Matching a component name the way people say it -------------------------------------

@pytest.mark.parametrize("query, expected", [
    ("issuetracker", "issuetracker"),
    ("Issue Tracker", "issuetracker"),
    ("the issue tracker subsystem", "issuetracker"),
    ("the checker module", "checker"),
    ("checker component", "checker"),
    ("matcher", "matchers"),
    ("the matchers package", "matchers"),
    ("CI scripts", "ci-scripts"),
    (".github", ".github"),
    ("root files", ROOT),
    ("the repository root", ROOT),
    ("top level", ROOT),
    ("(root)", ROOT),
])
def test_match_component(query, expected):
    assert match_component(query, NAMES) == expected


@pytest.mark.parametrize("query", ["jira", "the authentication logic", "", "the module"])
def test_no_guessing_when_nothing_matches(query):
    assert match_component(query, NAMES) is None


def test_a_folder_named_like_a_filler_word_is_still_found():
    assert match_component("code", ["code", "docs"]) == "code"


# --- The lookups, with a pretend Neo4j ---------------------------------------------------

class FakeRecord:
    def __init__(self, data):
        self._data = data

    def data(self):
        return self._data


class FakeDriver:
    """Answers each query from canned rows, picked by what the query reads."""

    def __init__(self, experts=(), contributors=()):
        self.components = [{"key": f"{REPO}:{name}", "name": name} for name in NAMES]
        self.experts, self.contributors = list(experts), list(contributors)
        self.calls, self.access_modes = [], []

    def session(self, **kwargs):
        driver = self

        class Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute_read(self, work):
                driver.access_modes.append(kwargs.get("default_access_mode"))
                return work(driver)

        return Session()

    def run(self, query, **params):  # the transaction
        self.calls.append((query, params))
        rows = (self.experts if "EXPERT_IN" in query else self.contributors if "CONTRIBUTED_TO" in query
                else self.components)
        return [FakeRecord(row) for row in rows]


def person(contributor_id, name=None, login=None, **activity):
    return {"contributor_id": contributor_id, "name": name, "login": login, "is_bot": False,
            "commit_count": 9, "lines_changed": 312, "review_count": 3,
            "last_active": Neo4jDateTime.from_native(WHEN)} | activity


def test_resolve_takes_names_as_people_say_them_or_full_keys():
    driver = FakeDriver()
    assert nt.resolve_component_key("the issue tracker subsystem", driver=driver) == f"{REPO}:issuetracker"
    assert nt.resolve_component_key(f"{REPO}:checker", driver=driver) == f"{REPO}:checker"
    assert nt.resolve_component_key("jira", driver=driver) is None
    assert [params["repo"] for _, params in driver.calls] == [None, REPO, None]  # a full key narrows to its repo


def test_experts_come_back_best_first_as_expert_rows():
    driver = FakeDriver(experts=[person("github:7642330", "Pres Mihaylov", "presmihaylov", score=0.59),
                                 person("github:1", None, "mehdy", score=0.12, commit_count=2)])
    rows = nt.get_experts_for_component("the checker module", limit=3, driver=driver)

    query, params = driver.calls[-1]
    assert "EXPERT_IN" in query and "NOT coalesce(p.is_bot, false)" in query
    assert params == {"key": f"{REPO}:checker", "limit": 3}
    assert all(mode == READ_ACCESS for mode in driver.access_modes)
    first = rows[0]
    assert (first.contributor.contributor_id, first.contributor.display_name, first.contributor.github_login) == \
        ("github:7642330", "Pres Mihaylov", "presmihaylov")
    assert (first.component_key, first.score, first.commit_count, first.lines_changed, first.review_count) == \
        (f"{REPO}:checker", 0.59, 9, 312, 3)
    assert first.last_active == WHEN
    assert rows[1].contributor.display_name == "mehdy"  # no name on the account: the login


def test_contributors_include_people_without_a_github_account_and_bots():
    driver = FakeDriver(contributors=[person("github:7642330", "Pres Mihaylov", "presmihaylov"),
                                      person("email:someone@example.com", "Cristhyano", None, commit_count=1),
                                      person("github:2", None, "dependabot[bot]", is_bot=True, commit_count=1)])
    rows = nt.get_component_contributors("checker", driver=driver)
    assert [(r.contributor.display_name, r.contributor.is_bot) for r in rows] == [
        ("Pres Mihaylov", False), ("Cristhyano", False), ("dependabot[bot]", True)]
    assert all(r.component_key == f"{REPO}:checker" for r in rows)


def test_an_unknown_component_finds_nobody_without_asking_for_experts():
    driver = FakeDriver(experts=[person("github:1", "Ada")])
    assert nt.get_experts_for_component("jira", driver=driver) == []
    assert nt.get_component_contributors("jira", driver=driver) == []
    assert not any("EXPERT_IN" in query or "CONTRIBUTED_TO" in query for query, _ in driver.calls)


# --- Optional: the real todocheck graph ----------------------------------------------------

@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and expertise scores; set RUN_NEO4J_TESTS=1")
def test_live_experts_and_contributors_of_checker(local_env):
    from retrieval.backend import get_graph_driver

    driver = get_graph_driver()
    experts = nt.get_experts_for_component("the checker module", driver=driver)
    assert experts and experts[0].contributor.github_login == "presmihaylov"
    assert all(e.component_key == f"{REPO}:checker" and 0 < e.score <= 1 for e in experts)
    contributors = nt.get_component_contributors("checker", driver=driver)
    assert len(contributors) > len(experts)  # people with one commit there count as contributors only
    assert nt.resolve_component_key("issue tracker", driver=driver) == f"{REPO}:issuetracker"
