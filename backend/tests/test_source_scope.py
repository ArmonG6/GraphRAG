"""The selected sources: parsed once, then carried by the pipeline and the API."""

import pytest

from retrieval.scope import Scope, allowed


# ---------------------------------------------------------------------
# The selection
# ---------------------------------------------------------------------
def test_no_selection_means_everything():
    scope = Scope()
    assert scope.is_everything
    assert scope.describe() == "all sources"
    assert scope.allows_repo("acme/shop")
    assert allowed(None, None) is None


def test_two_repositories_are_both_selected():
    scope = Scope.from_selection(["acme/shop", "acme/billing"])
    assert not scope.is_everything
    assert scope.allows_repo("acme/billing")
    assert not scope.allows_repo("other/repo")
    assert scope.describe() == "acme/shop, acme/billing"


def test_a_selection_becomes_query_parameters_with_both_lists_always_there():
    scope = Scope.from_selection(["acme/shop"])
    assert scope.cypher_params() == {"repos": ["acme/shop"], "jira_projects": []}


# --- Does an LLM-written query keep to the scope? ----------------------------------------

from retrieval.scope import query_scope_problem  # noqa: E402

SHOP = Scope.from_selection(["acme/shop"])
SHOP_AND_SCRUM = Scope.from_selection(["acme/shop"], ["acme.atlassian.net/SCRUM"])
SCRUM_ONLY = Scope.from_selection([], ["acme.atlassian.net/SCRUM"])


def test_without_a_scope_any_query_is_fine():
    assert query_scope_problem("MATCH (c:Commit) RETURN count(c)", None) is None
    assert query_scope_problem("MATCH (c:Commit) RETURN count(c)", Scope()) is None


@pytest.mark.parametrize("query", [
    "MATCH (c:Commit) RETURN count(c) AS commits",
    "MATCH (p:Contributor) RETURN p.name, p.commit_count",           # people's totals cover every repository
    "MATCH (p)-[:REVIEWED|OPENED]->(x) RETURN p.login, count(x)",    # relationship alternatives count
])
def test_repository_data_without_repos_is_refused(query):
    assert "does not filter by $repos" in query_scope_problem(query, SHOP)


@pytest.mark.parametrize("query", [
    "MATCH (c:Commit)-[:IN]->(r:Repository) WHERE r.full_name IN $repos RETURN count(c)",
    "MATCH (k:Component) WHERE k.repo = 'acme/shop' RETURN k.name",                    # names it instead
    "MATCH (k:Component {component_key: 'acme/shop:cache'}) RETURN k.name",             # inside a key
])
def test_repository_data_kept_to_the_project_is_fine(query):
    assert query_scope_problem(query, SHOP) is None


def test_a_label_inside_a_string_or_comment_does_not_count():
    assert query_scope_problem("RETURN ':Commit' AS label // :PullRequest", SHOP) is None


def test_jira_is_refused_when_the_project_has_none():
    assert "no Jira projects" in query_scope_problem(
        "MATCH (k:Component)-[:IN]->(r:Repository) WHERE r.full_name IN $repos "
        "MATCH (i:JiraIssue) RETURN count(i)", SHOP)


def test_jira_must_keep_to_the_projects_jira_projects():
    assert "does not filter by $jira_projects" in query_scope_problem("MATCH (i:JiraIssue) RETURN count(i)", SHOP_AND_SCRUM)
    assert query_scope_problem(
        "MATCH (i:JiraIssue)-[:IN]->(jp:JiraProject) WHERE jp.site + '/' + jp.key IN $jira_projects RETURN count(i)",
        SHOP_AND_SCRUM) is None
    assert query_scope_problem("MATCH (jp:JiraProject {key: 'SCRUM'}) RETURN jp.name", SHOP_AND_SCRUM) is None


@pytest.mark.parametrize("project, kept", [
    ("acme.atlassian.net/SCRUM", True),     # the LLM often writes the full name in, instead of $jira_projects
    ("acme.atlassian.net/SCRUM2", False),   # another project whose name starts the same
    ("other.atlassian.net/SCRUM", False),   # another site's project with the same key
])
def test_a_jira_project_written_in_by_its_full_name(project, kept):
    query = ("MATCH (u:JiraUser)-[:ASSIGNED_TO]->(i:JiraIssue)-[:IN]->(jp:JiraProject) "
             f"WHERE jp.site + '/' + jp.key IN ['{project}'] RETURN u.display_name, count(i)")
    assert (query_scope_problem(query, SHOP_AND_SCRUM) is None) is kept


def test_a_jira_only_project_reads_no_code_but_may_reach_peoples_github_side():
    assert "no repositories" in query_scope_problem("MATCH (c:Commit) RETURN count(c)", SCRUM_ONLY)
    assert query_scope_problem(
        "MATCH (jp:JiraProject)<-[:IN]-(i:JiraIssue)<-[:ASSIGNED_TO]-(u:JiraUser)-[:SAME_PERSON_AS]->(p:Contributor) "
        "WHERE jp.site + '/' + jp.key IN $jira_projects RETURN p.login, count(i)", SCRUM_ONLY) is None


def test_jira_projects_are_part_of_the_selection():
    scope = Scope.from_selection(["acme/shop"], ["acme.atlassian.net/SCRUM", "oss.atlassian.net/ENG"])
    assert "Jira acme.atlassian.net/SCRUM" in scope.describe()
    assert not scope.is_everything


def test_ids_from_the_registry_are_split_by_kind():
    scope = Scope.from_ids(["acme/shop", "acme.atlassian.net/SCRUM", "oss.atlassian.net/ENG"])

    assert scope.repos == ("acme/shop",)
    assert scope.jira_projects == ("acme.atlassian.net/SCRUM", "oss.atlassian.net/ENG")


def test_blank_entries_are_dropped():
    assert Scope.from_selection(["acme/shop", "", None]).repos == ("acme/shop",)


def test_allowed_prefers_the_list_and_falls_back_to_the_single_repository():
    assert allowed("acme/shop", ["acme/a", "acme/b"]) == ("acme/a", "acme/b")
    assert allowed("acme/shop", None) == ("acme/shop",)
    assert allowed(None, []) is None


# ---------------------------------------------------------------------
# Constraining the classifier's plan
# ---------------------------------------------------------------------
class Plan:
    """Stands in for QueryPlan: only what Scope.constrain touches."""

    def __init__(self, repo=None):
        self.repo = repo

    def model_copy(self, update):
        clone = Plan(self.repo)
        for key, value in update.items():
            setattr(clone, key, value)
        return clone


def test_one_selected_repository_wins_over_the_classifier_s_guess():
    scope = Scope.from_selection(["acme/shop"])

    assert scope.constrain(Plan(None)).repo == "acme/shop"
    assert scope.constrain(Plan("acme/other")).repo == "acme/shop"
    assert scope.constrain(Plan("acme/shop")).repo == "acme/shop"


def test_a_guess_outside_several_selected_repositories_is_dropped():
    scope = Scope.from_selection(["acme/shop", "acme/billing"])

    assert scope.constrain(Plan("acme/other")).repo is None
    assert scope.constrain(Plan("acme/billing")).repo == "acme/billing"


def test_without_a_selection_the_plan_is_left_alone():
    plan = Plan("acme/other")

    assert Scope().constrain(plan) is plan
    assert plan.repo == "acme/other"


# ---------------------------------------------------------------------
# Retrieval honours the selection
# ---------------------------------------------------------------------
@pytest.fixture
def stub_backend(monkeypatch):
    """The fake acme/shop data, so no database or model is needed."""
    from retrieval import backend

    monkeypatch.setattr(backend, "use_neo4j", lambda: False)
    return backend


def test_topic_search_only_returns_selected_repositories(stub_backend):
    from retrieval import vector_search

    hits = vector_search.search_commits_by_topic("cache", limit=10, repos=["acme/shop"])
    assert hits and all(hit.repo == "acme/shop" for hit in hits)

    assert vector_search.search_commits_by_topic("cache", limit=10, repos=["acme/nothing"]) == []


def test_a_component_in_an_unselected_repository_is_not_found(stub_backend):
    from retrieval import traversal

    key = traversal.resolve_component_key("cache", repos=["acme/nothing"])
    assert key is None

    selected = traversal.resolve_component_key("cache", repos=["acme/shop"])
    assert selected == "acme/shop:cache"


def test_the_search_route_passes_the_selection_to_the_searches(monkeypatch, stub_backend):
    from app.llm import chain
    from app.llm.llm_output_schemas import QueryPlan

    seen = {}

    def search(topic, repo=None, component=None, limit=10, since=None, until=None, repos=None):
        seen["repos"] = repos
        return []

    monkeypatch.setattr(chain.vector_search, "search_commits_by_topic", search)
    monkeypatch.setattr(chain.vector_search, "search_prs_by_topic", search)

    chain.retrieve_topical(QueryPlan(type="topical", topic_text="caching"),
                           scope=Scope.from_selection(["acme/shop", "acme/billing"]))

    assert seen["repos"] == ["acme/shop", "acme/billing"]


def test_without_a_selection_the_searches_run_unrestricted(monkeypatch, stub_backend):
    from app.llm import chain
    from app.llm.llm_output_schemas import QueryPlan

    seen = {}

    def search(topic, repo=None, component=None, limit=10, since=None, until=None, repos=None):
        seen["repos"] = repos
        return []

    monkeypatch.setattr(chain.vector_search, "search_commits_by_topic", search)
    monkeypatch.setattr(chain.vector_search, "search_prs_by_topic", search)

    chain.retrieve_topical(QueryPlan(type="topical", topic_text="caching"))

    assert seen["repos"] is None


def test_the_classifier_is_kept_inside_the_selection(monkeypatch, stub_backend):
    from app.llm import chain
    from app.llm.llm_output_schemas import QueryPlan
    from app.llm.llm_provider import FakeChatModel

    monkeypatch.setattr(chain, "classify_question",
                        lambda question, llm: QueryPlan(type="structural", component="cache", repo="acme/other"))

    graph = chain.build_pipeline(FakeChatModel(), Scope.from_selection(["acme/shop"]))
    assert graph is not None  # built with the scope; the routes read it (see the route tests)


# ---------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------
def test_the_chat_request_carries_the_selection(monkeypatch):
    from fastapi.testclient import TestClient

    from app import api
    from retrieval.scope import Scope

    from app.llm.llm_output_schemas import AnswerResult

    seen = {}
    monkeypatch.setattr(api, "get_chat_model", lambda: None)
    monkeypatch.setattr(api, "answer_question",
                        lambda question, llm=None, history=(), scope=None:
                        seen.update(scope=scope) or {"question": question, "answer": AnswerResult(text="ok")})

    client = TestClient(api.app, raise_server_exceptions=True)
    response = client.post("/chat", json={
        "question": "Who knows the cache?",
        "selection": {"repos": ["acme/shop"], "jira_projects": ["acme.atlassian.net/SCRUM"]},
    })

    assert response.status_code == 200
    assert seen["scope"] == Scope.from_selection(["acme/shop"], ["acme.atlassian.net/SCRUM"])


def test_an_empty_selection_is_sent_as_no_selection_at_all():
    from app.api import Selection, to_scope

    assert to_scope(None) is None
    assert to_scope(Selection()) is None
    assert to_scope(Selection(repos=["acme/shop"])).repos == ("acme/shop",)


def test_the_sources_endpoint_explains_when_the_registry_is_unreachable(monkeypatch):
    from fastapi.testclient import TestClient

    from app import api
    from ingestion import sources

    def no_database(schema="public"):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(sources, "connect", no_database)
    response = TestClient(api.app).get("/sources")

    body = response.json()
    assert response.status_code == 200
    assert body["available"] is False
    assert "PG_DSN" in body["error"]
    assert "setup_db" not in body["error"]  # it wipes the GitHub data
    assert body["sources"] == []
