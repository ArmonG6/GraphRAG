import os
from datetime import datetime, timezone

import pytest
from neo4j import READ_ACCESS
from neo4j.time import DateTime as Neo4jDateTime

from retrieval import neo4j_traversal as nt
from retrieval.components import ROOT, match_component
from retrieval.people import match_rank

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
    assert match_component("the packages folder", ["packages", "src"]) == "packages"
    assert match_component("components directory", ["components", "lib"]) == "components"
    assert match_component("the auth code", ["auth", "code"]) == "auth"  # a real name comes first


def test_an_exact_name_wins_over_a_looser_match():
    assert match_component("api", ["Api", "api"]) == "api"
    assert match_component("root", [ROOT, "root"]) == "root"


# --- The lookups, with a pretend Neo4j ---------------------------------------------------

class FakeRecord:
    def __init__(self, data):
        self._data = data

    def data(self):
        return self._data


class FakeDriver:
    """Answers each query from canned rows, picked by what the query reads."""

    def __init__(self, experts=(), contributors=(), people=(), person_components=(), commits=()):
        self.components = [{"key": f"{REPO}:{name}", "name": name} for name in NAMES]
        self.experts, self.contributors = list(experts), list(contributors)
        self.people, self.person_components, self.commits = list(people), list(person_components), list(commits)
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
        if "aliases" in query:
            rows = self.people
        elif "llm_summary" in query:
            rows = self.commits
        elif "contributor_id: $id" in query:
            rows = self.person_components
        elif "EXPERT_IN" in query:
            rows = self.experts
        elif "CONTRIBUTED_TO" in query:
            rows = self.contributors
        elif "key" in params:  # COMPONENT_BY_KEY
            rows = [row for row in self.components if row["key"] == params["key"]]
        else:
            rows = self.components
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
    # a full key is one lookup on the key; names read the components (of the given repo, if any)
    # $repos (the app's selection) is always passed, and is None when nothing is selected.
    assert [params for _, params in driver.calls] == [
        {"repo": None, "repos": None}, {"key": f"{REPO}:checker"}, {"repo": None, "repos": None},
    ]


def test_an_exact_key_is_never_matched_to_another_component():
    driver = FakeDriver()
    driver.components.append({"key": f"{REPO}:root", "name": "root"})  # a folder really called root
    assert nt.resolve_component_key(f"{REPO}:root", driver=driver) == f"{REPO}:root"
    assert nt.resolve_component_key(f"{REPO}:{ROOT}", driver=driver) == f"{REPO}:{ROOT}"
    assert nt.resolve_component_key("root", driver=driver) == f"{REPO}:root"  # the exact name wins
    assert nt.resolve_component_key("root files", driver=driver) == f"{REPO}:{ROOT}"


def test_a_full_key_that_does_not_exist_is_matched_by_name_in_its_repo():
    driver = FakeDriver()
    assert nt.resolve_component_key(f"{REPO}:matcher", driver=driver) == f"{REPO}:matchers"
    assert driver.calls[-1][1] == {"repo": REPO, "repos": [REPO]}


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


# --- People -------------------------------------------------------------------------------

PRES = {"name": "Pres Mihaylov", "login": "presmihaylov", "contributor_id": "github:7642330",
        "aliases": ["Preslav Mihaylov", "preslavmihaylov"]}


@pytest.mark.parametrize("query, rank", [
    ("presmihaylov", 0), ("Pres Mihaylov", 0), ("Preslav Mihaylov", 0), ("@presmihaylov", 0), ("github:7642330", 0),
    ("Preslav", 1), ("mihaylov", 1), ("PRESLAV", 1),
    ("presm", 2), ("slav", 2),
    ("Gavin", None), ("", None),
])
def test_match_rank_uses_github_names_logins_and_git_author_names(query, rank):
    assert match_rank(query, [PRES["name"], *PRES["aliases"]], PRES["login"], PRES["contributor_id"]) == rank


def test_a_hyphenated_login_is_matched_word_by_word():
    assert match_rank("ben", ["Jasper Ben Orschulko"], "Jasper-Ben", "github:1") == 1
    assert match_rank("ben", ["Benjamin Sparks"], "bengsparks", "github:2") == 2


def a_person(contributor_id, name, login, aliases, **totals):
    return {"contributor_id": contributor_id, "name": name, "login": login, "is_bot": False, "aliases": aliases,
            "commit_count": 1, "pr_count": 0, "review_count": 0,
            "first_active": Neo4jDateTime.from_native(datetime(2020, 7, 18, tzinfo=timezone.utc)),
            "last_active": Neo4jDateTime.from_native(WHEN)} | totals


PEOPLE = [
    a_person("github:7642330", "Pres Mihaylov", "presmihaylov", ["Preslav Mihaylov", "preslavmihaylov"],
             commit_count=135, pr_count=60, review_count=52),
    a_person("email:pmihaylov@bottlepay.com", "pmihaylov_bp", None, ["pmihaylov_bp"]),
]
A_COMMIT = {"sha": "b2701e29396f0bd38dc48cd5b5009d42d9597617", "repo": REPO,
            "message": "implement apitoken authentication method for JIRA issue tracker (#174)",
            "summary": "Adds API token authentication for Jira.", "committed_at": Neo4jDateTime.from_native(WHEN),
            "additions": 130, "deletions": 39, "author_name": "Preslav Mihaylov", "author_email": "x@example.com",
            "user_id": 7642330, "login": "presmihaylov", "user_name": "Pres Mihaylov", "user_type": "User",
            "paths": ["README.md", "issuetracker/internal/jira/jira.go"]}


def a_component(name, is_expert, score, commits, reviews=0, lines=100):
    return {"key": f"{REPO}:{name}", "is_expert": is_expert} | person(
        "github:7642330", "Pres Mihaylov", "presmihaylov", score=score, commit_count=commits,
        review_count=reviews, lines_changed=lines)


PRES_COMPONENTS = [
    a_component("images", True, 1.0, 3),          # tiny folder, only him: 100%, but few commits
    a_component("checker", True, 0.59, 9),
    a_component("issuetracker", True, 0.57, 21),
    a_component(ROOT, False, 0.05, 2, lines=500),
    a_component("testing", True, 0.55, 43),     # an expert, but test folders go last
    a_component("config", False, 0.08, 4, reviews=3),
]


def profile_driver():
    return FakeDriver(people=PEOPLE, commits=[A_COMMIT], person_components=PRES_COMPONENTS)


def test_a_profile_is_found_through_a_git_author_name():
    driver = profile_driver()
    profile = nt.get_contributor_activity("Preslav", driver=driver)

    assert (profile.contributor.contributor_id, profile.contributor.display_name) == ("github:7642330", "Pres Mihaylov")
    assert (profile.commit_count, profile.pr_count, profile.review_count) == (135, 60, 52)
    assert profile.last_active == WHEN and profile.first_active.year == 2020
    assert profile.other_names == ["Preslav Mihaylov", "preslavmihaylov"]  # how "Preslav" found him
    assert [r.component_key.split(":")[1] for r in profile.top_components] == ["issuetracker", "checker", "images", "testing"]
    assert profile.top_components[1].score == 0.59
    assert [r.component_key.split(":")[1] for r in profile.other_components] == ["config", ROOT]
    [recent] = profile.recent_commits
    assert recent.sha.startswith("b2701e2") and recent.summary == "Adds API token authentication for Jira."
    assert recent.component_keys == [f"{REPO}:{ROOT}", f"{REPO}:issuetracker"]
    assert profile.other_matches == []  # "Preslav" isn't in pmihaylov_bp
    assert driver.calls[0][1] == {"q": "preslav"}
    assert all(params.get("id") == "github:7642330" for _, params in driver.calls[1:])
    assert all(mode == READ_ACCESS for mode in driver.access_modes)


def test_profile_lists_are_capped():
    rows = [a_component(f"pkg{i}", i % 2 == 0, 0.5, i + 1) for i in range(14)]
    experts, others = nt.split_components(rows)
    assert len(experts) == len(others) == nt.TOP_COMPONENTS_IN_PROFILE
    assert experts[0].commit_count == 13 and others[0].commit_count == 14


def test_names_already_shown_are_not_repeated_as_other_names():
    driver = profile_driver()
    driver.people = [PEOPLE[0] | {"aliases": ["Pres Mihaylov", "presmihaylov", "Preslav Mihaylov"]}]
    assert nt.get_contributor_activity("Preslav", driver=driver).other_names == ["Preslav Mihaylov"]


def test_an_ambiguous_name_profiles_the_best_match_and_lists_the_others():
    profile = nt.get_contributor_activity("Mihaylov", driver=profile_driver())
    assert profile.contributor.github_login == "presmihaylov"  # a whole word of his name beats part of a login
    assert [p.display_name for p in profile.other_matches] == ["pmihaylov_bp"]


def test_nobody_matches():
    driver = profile_driver()
    assert nt.get_contributor_activity("Gavin", driver=driver) is None
    assert nt.get_contributor_activity("  ", driver=driver) is None
    assert len(driver.calls) == 1  # no profile queries for nobody, and none at all for an empty name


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


@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1",
                    reason="needs Neo4j with todocheck data and expertise scores; set RUN_NEO4J_TESTS=1")
def test_live_profile_found_through_a_git_author_name(local_env):
    from retrieval.backend import get_graph_driver

    profile = nt.get_contributor_activity("Preslav", driver=get_graph_driver())
    assert profile.contributor.github_login == "presmihaylov"
    assert profile.commit_count > 100 and profile.review_count > 0 and profile.pr_count > 0
    assert profile.top_components and profile.recent_commits
