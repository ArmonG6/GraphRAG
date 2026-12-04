"""Jira issues in the answer pipeline: the search query, the hits, and how they are cited."""

import importlib
import re
from datetime import date, datetime, timezone

import dotenv
import pytest
from neo4j.time import DateTime as Neo4jDateTime

from app.llm.context_assembly import assemble_context
from ingestion import sync_github_graph, sync_jira_graph
from retrieval import issues, neo4j_issues
from retrieval.models import IssueHit, JiraPerson

SITE = "acme.atlassian.net"
WHEN = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)


def a_row(**overrides):
    row = {
        "key": "SCRUM-52", "site": SITE, "project_key": "SCRUM",
        "summary": "Load Jira issues into Neo4j, linked to commits and people",
        "description": "Issues, comments and changelog, joined to people by email.",
        "status": "In Progress", "issue_type": "Story", "priority": "High",
        "labels": ["jira", "graph"], "created_at": Neo4jDateTime.from_native(WHEN),
        "updated_at": None, "resolved_at": None, "url": f"https://{SITE}/browse/SCRUM-52",
        "uid": 12, "score": 1.87,
        "assignee_id": "acc-armon", "assignee_name": "Armon Gan", "assignee_login": "ArmonG6",
        "reporter_id": "acc-ada", "reporter_name": "Ada Lovelace", "reporter_login": None,
    }
    return row | overrides


def hit(**overrides) -> IssueHit:
    base = dict(
        issue_key=f"{SITE}/SCRUM-52", key="SCRUM-52", site=SITE, project_key="SCRUM",
        summary="Load Jira issues into Neo4j", description="Issues and comments.",
        status="In Progress", issue_type="Story", priority="High", labels=["jira"],
        created_at=WHEN, updated_at=None, resolved_at=None,
        assignee=JiraPerson(account_id="acc-armon", name="Armon Gan", github_login="ArmonG6"),
        reporter=JiraPerson(account_id="acc-ada", name="Ada Lovelace"),
        url="https://acme.atlassian.net/browse/SCRUM-52", score=1.9,
    )
    return IssueHit(**(base | overrides))


# --- The query -----------------------------------------------------------------------

def test_a_topic_becomes_an_or_of_its_words():
    assert neo4j_issues.lucene_query("payment retries") == "payment OR retries"


def test_the_question_s_words_are_left_out_of_the_query():
    query = neo4j_issues.lucene_query("what did we do about the payment retries?")

    assert query == "payment OR retries"


def test_query_syntax_in_the_question_never_reaches_the_index():
    query = neo4j_issues.lucene_query('cache:/v2 "flaky" (retry*)')

    # Only words of three letters or more survive, so "(" or '"' can never become Lucene syntax.
    assert query == "cache OR flaky OR retry"


def test_a_topic_with_no_words_to_search_returns_nothing():
    assert neo4j_issues.lucene_query("?!") == ""
    assert neo4j_issues.search_issues("?!") == []


def test_duplicate_words_are_searched_once():
    assert neo4j_issues.lucene_query("retry retry backoff") == "retry OR backoff"


def test_the_graph_loader_and_the_search_agree_on_the_index_name():
    assert sync_jira_graph.ISSUE_INDEX == neo4j_issues.ISSUE_INDEX


# The variables in the issue queries, and the loader step that writes those nodes.
QUERY_NODES = {"i": "jira_issues", "p": "jira_projects", "s": "jira_sprints", "a": "jira_users", "r": "jira_users"}


def saved_properties(step):
    """The properties sync_jira_graph gives a node: its columns, with "id" saved as pg_id."""
    _label, select = sync_jira_graph.NODE_STEPS[step]
    columns = select.removeprefix("SELECT ").split(" FROM ")[0].split(",")
    return {re.split(r"[.\s]", column.strip())[-1] for column in columns} - {"id"} | {"pg_id"}


@pytest.mark.parametrize("query", ["SEARCH_ISSUES", "PERSON_ISSUES", "ISSUES_BY_KEY", "SPRINT_ISSUES"])
def test_the_issue_queries_read_only_what_the_graph_loader_saves(query):
    # Neo4j returns null for a property no node has, so a wrong name reads as "assigned to nobody".
    read = re.findall(r"\b([ipsar])\.(\w+)", getattr(neo4j_issues, query))
    assert read
    assert [f"{node}.{name}" for node, name in read if name not in saved_properties(QUERY_NODES[node])] == []


def test_importing_the_graph_loaders_leaves_the_environment_alone(monkeypatch):
    # They used to read backend/.env on import, so every test after this file ran with the
    # developer's real settings: the live Neo4j and the model key.
    calls = []
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: calls.append(args) or True)

    importlib.reload(sync_github_graph)
    importlib.reload(sync_jira_graph)

    assert calls == []


# --- The hits ------------------------------------------------------------------------

def test_an_issue_row_becomes_a_hit_whose_id_survives_two_sites():
    issue = neo4j_issues.to_issue_hit(a_row())

    # A bare SCRUM-52 can exist on two Jira sites, so the citation ID carries the site.
    assert issue.issue_key == f"{SITE}/SCRUM-52"
    assert issue.key == "SCRUM-52"
    assert issue.score == 1.87
    assert issue.assignee.github_login == "ArmonG6"
    assert issue.reporter.github_login is None


def test_a_row_without_a_creation_time_is_skipped():
    assert neo4j_issues.to_issue_hit(a_row(created_at=None)) is None


def test_an_issue_without_a_project_still_has_one_inferred_from_its_key():
    issue = neo4j_issues.to_issue_hit(a_row(project_key=None))

    assert issue.project_key == "SCRUM"


def test_the_search_passes_the_selection_and_the_time_limit():
    seen = {}

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_read(self, work):
            return work(self)

        def run(self, cypher, **params):
            seen["cypher"], seen["params"] = cypher, params
            return []

    class FakeDriver:
        def session(self, default_access_mode=None):
            assert default_access_mode is not None  # read access only
            return FakeSession()

    neo4j_issues.search_issues("payment", projects=[f"{SITE}/SCRUM"], limit=5,
                               since=date(2026, 1, 1), driver=FakeDriver())

    assert seen["params"]["projects"] == [f"{SITE}/SCRUM"]
    assert seen["params"]["index"] == neo4j_issues.ISSUE_INDEX
    assert seen["params"]["limit"] == 5
    assert "IN $projects" in seen["cypher"]
    assert "$text" in seen["cypher"]


def test_a_graph_without_the_index_finds_nothing_instead_of_failing():
    class BrokenDriver:
        def session(self, default_access_mode=None):
            raise RuntimeError("There is no procedure with the name `db.index.fulltext.queryNodes` "
                               "registered for this database instance. No such index: jira_issue_text")

    assert neo4j_issues.search_issues("payment", driver=BrokenDriver()) == []


def test_the_fake_data_has_no_jira(monkeypatch):
    from retrieval import backend

    monkeypatch.setattr(backend, "use_neo4j", lambda: False)
    assert issues.search_issues_by_topic("payment") == []


# --- The context the answer reads ----------------------------------------------------

def test_an_issue_is_cited_by_site_and_key_with_its_people():
    context = assemble_context(topic="jira graph", issue_hits=[hit()])

    assert "## Jira issues matching" in context.text
    assert "[Issue1] SCRUM-52 in SCRUM (acme.atlassian.net)" in context.text
    assert context.citations["Issue1"].kind == "issue"
    assert context.citations["Issue1"].ref_id == f"{SITE}/SCRUM-52"
    assert "assigned to [Contributor1] Armon Gan, GitHub ArmonG6" in context.text
    assert context.citations["Contributor1"].ref_id == "acc-armon"
    assert "reported by [Contributor2] Ada Lovelace" in context.text


def test_issues_are_listed_before_commits():
    from retrieval.models import CommitHit, ContributorRef

    commit = CommitHit(
        sha="a" * 40, repo="acme/shop", message="fix webhooks", committed_at=WHEN,
        author=ContributorRef(contributor_id="github:1", display_name="Ada"),
        similarity=0.5,
    )
    context = assemble_context(topic="webhooks", issue_hits=[hit()], commit_hits=[commit])

    assert context.text.index("Jira issues") < context.text.index("Commits matching")


def test_issues_that_do_not_fit_are_counted_as_omitted():
    many = [hit(issue_key=f"{SITE}/SCRUM-{n}", key=f"SCRUM-{n}",
                description="word " * 400) for n in range(1, 30)]
    context = assemble_context(topic="everything", issue_hits=many, max_chars=2000)

    assert context.omitted.get("issues", 0) > 0
    assert len(context.text) <= 2000
    # Every issue tag that made it into the lookup table is in the text: nothing is cited twice
    # or dropped from one but not the other.
    assert all(f"[{label}]" in context.text for label, c in context.citations.items() if c.kind == "issue")


# --- Which questions search Jira -----------------------------------------------------

def _topical(monkeypatch):
    from app.llm import chain
    from app.llm.llm_output_schemas import QueryPlan

    calls = []

    def search(topic, projects=None, limit=10, since=None, until=None):
        calls.append({"projects": projects})
        return []

    monkeypatch.setattr(chain.issues, "search_issues_by_topic", search)
    return chain, QueryPlan(type="topical", topic_text="payment retries"), calls


def test_a_selection_without_jira_does_not_search_jira(monkeypatch):
    from retrieval.scope import Scope

    chain, plan, calls = _topical(monkeypatch)
    update = chain.retrieve_topical(plan, scope=Scope.from_selection(["acme/shop"]))

    assert calls == []
    assert update["issue_hits"] == []


def test_a_selection_with_jira_projects_searches_only_those(monkeypatch):
    from retrieval.scope import Scope

    chain, plan, calls = _topical(monkeypatch)
    scope = Scope.from_selection(["acme/shop"], [f"{SITE}/SCRUM", "oss.atlassian.net/ENG"])
    chain.retrieve_topical(plan, scope=scope)

    assert calls == [{"projects": [f"{SITE}/SCRUM", "oss.atlassian.net/ENG"]}]


def test_without_a_selection_jira_is_searched_without_a_project_limit(monkeypatch):
    chain, plan, calls = _topical(monkeypatch)
    chain.retrieve_topical(plan)

    assert calls == [{"projects": None}]


def test_an_issue_and_its_people_are_recorded_in_the_evidence():
    from app.llm.evidence import returned_ids

    # The answer cites the people too, so without them the app warns that no lookup returned them.
    assert returned_ids([hit()]) == [f"{SITE}/SCRUM-52", "acc-armon", "acc-ada"]


# --- A person's own issues ------------------------------------------------------------

def test_a_person_s_issues_come_through_their_jira_account():
    seen = {}

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_read(self, work):
            return work(self)

        def run(self, cypher, **params):
            seen["cypher"], seen["params"] = cypher, params
            return []

    class FakeDriver:
        def session(self, default_access_mode=None):
            return FakeSession()

    neo4j_issues.issues_for_person("@Ada", projects=[f"{SITE}/SCRUM"], limit=3, driver=FakeDriver())

    assert seen["params"] == {"q": "ada", "projects": [f"{SITE}/SCRUM"], "limit": 3}
    # Reached through the email match, never by guessing a Jira name.
    assert "SAME_PERSON_AS" in seen["cypher"]
    assert "ASSIGNED_TO|REPORTED|CREATED" in seen["cypher"]


def test_a_person_with_no_name_costs_no_query():
    assert neo4j_issues.issues_for_person("   ") == []


def test_the_relation_that_put_the_issue_on_the_person_is_kept():
    issue = neo4j_issues.to_issue_hit(a_row(relation="ASSIGNED"))

    assert issue.relation == "assigned"


def test_a_topic_search_has_no_relation():
    assert neo4j_issues.to_issue_hit(a_row()).relation is None


def _structural(monkeypatch):
    from app.llm import chain
    from app.llm.llm_output_schemas import QueryPlan

    calls = []

    def for_person(name, projects=None, limit=10):
        calls.append({"name": name, "projects": projects})
        return []

    monkeypatch.setattr(chain.issues, "issues_for_person", for_person)
    return chain, QueryPlan(type="structural", person="Ada"), calls


def test_a_person_question_reads_their_jira_issues(monkeypatch):
    from retrieval.scope import Scope

    chain, plan, calls = _structural(monkeypatch)
    chain.retrieve_structural(plan, scope=Scope.from_selection(["acme/shop"], [f"{SITE}/SCRUM"]))

    assert calls == [{"name": "Ada", "projects": [f"{SITE}/SCRUM"]}]


def test_a_person_question_without_jira_in_scope_does_not_ask_jira(monkeypatch):
    from retrieval.scope import Scope

    chain, plan, calls = _structural(monkeypatch)
    update = chain.retrieve_structural(plan, scope=Scope.from_selection(["acme/shop"]))

    assert calls == []
    assert update["person_issues"] == []


def test_a_person_s_issues_are_listed_under_them_and_say_what_they_owe():
    from retrieval.models import ContributorRef, ContributorProfile

    person = ContributorRef(contributor_id="github:1", display_name="Ada Park")
    profile = ContributorProfile(contributor=person)
    context = assemble_context(
        profile=profile,
        person_issues=[hit(relation="assigned")],
        max_chars=4000,
    )

    assert "## Jira issues for Ada Park" in context.text
    assert "they are assigned it" in context.text
    # Right after the person, before anything else about the repository.
    assert context.text.index("Jira issues for") - context.text.index("Ada Park") < 400


# --- Questions that name an issue by key -------------------------------------------------

def test_an_issue_key_is_recognised_however_it_is_written():
    assert neo4j_issues.issue_keys("What is SCRUM-52 about?") == ["SCRUM-52"]
    assert neo4j_issues.issue_keys("compare scrum-52 and SCRUM-7, then SCRUM-52") == ["SCRUM-52", "SCRUM-7"]
    assert neo4j_issues.issue_keys("nothing to see here") == []


def test_a_named_issue_is_found_even_when_its_words_are_not_in_the_summary():
    """SCRUM-52 is a property, not indexed text: a word search for "SCRUM" would miss it."""
    queries = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_read(self, work):
            return work(self)

        def run(self, cypher, **params):
            queries.append((cypher, params))
            if "toUpper(i.key) IN $keys" in cypher:
                return [fake_record(a_row())]
            return []

    class FakeRecord:
        def __init__(self, data):
            self._data = data

        def data(self):
            return self._data

    def fake_record(data):
        return FakeRecord(data)

    class FakeDriver:
        def session(self, default_access_mode=None):
            return FakeSession()

    hits = neo4j_issues.search_issues("What is SCRUM-52 about?", driver=FakeDriver())

    assert [hit.key for hit in hits] == ["SCRUM-52"]
    assert queries[0][1]["keys"] == ["SCRUM-52"]


def test_the_key_lookup_respects_the_selected_jira_projects():
    seen = {}

    class RecordingSession:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_read(self, work):
            return work(self)

        def run(self, cypher, **params):
            seen["params"] = params
            return []

    class RecordingDriver:
        def session(self, default_access_mode=None):
            return RecordingSession()

    neo4j_issues.search_issues("SCRUM-52", projects=[f"{SITE}/SCRUM"], driver=RecordingDriver())

    # The key lookup is limited like the word search: a hidden project cannot be quoted.
    assert seen["params"]["projects"] == [f"{SITE}/SCRUM"]


# --- Sprints ------------------------------------------------------------------------

@pytest.mark.parametrize("question, expected", [
    ("whats sprint 2 looking like", "sprint 2"),
    ("What is the jira for sprint two looking like", "sprint 2"),  # people say "two"
    ("how is Sprint #11 going", "sprint 11"),
    ("sprint-three status", "sprint 3"),
    ("sprint planning notes", None),  # no number, no sprint
    ("twenty sprints later", None),   # the number must follow "sprint"
])
def test_a_sprint_is_recognised_in_the_question(question, expected):
    assert neo4j_issues.sprint_name(question) == expected


def test_a_sprint_question_returns_the_issues_in_that_sprint():
    """The sprint is a relationship, so no word search over issue text could find it."""
    queries = []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_read(self, work):
            return work(self)

        def run(self, cypher, **params):
            queries.append(cypher)
            if "IN_SPRINT" in cypher:
                return [Record(a_row())]
            return []

    class Record:
        def __init__(self, data):
            self._data = data

        def data(self):
            return self._data

    class Driver:
        def session(self, default_access_mode=None):
            return Session()

    hits = neo4j_issues.search_issues(
        "whats sprint 2 looking like", projects=[f"{SITE}/SCRUM"], driver=Driver())

    assert [hit.key for hit in hits] == ["SCRUM-52"]
    sprint_query = next(query for query in queries if "IN_SPRINT" in query)
    # A board reaches its project through FOR; it has no project_uid property of its own.
    assert "[:ON]->(b:JiraBoard)-[:FOR]->(p:JiraProject)" in sprint_query


def test_an_issue_from_a_sprint_says_which_sprint_in_the_context():
    context = assemble_context(
        topic="sprint 2",
        issue_hits=[hit(sprint="SCRUM Sprint 2")],
        max_chars=4000,
    )
    assert "in SCRUM Sprint 2" in context.text
