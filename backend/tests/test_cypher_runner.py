import os

import pytest
from neo4j import READ_ACCESS
from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable

from retrieval.cypher_runner import check_read_only, enforce_limit, run_cypher


# --- Layer 1: static read-only check -------------------------------------------

@pytest.mark.parametrize("query", [
    "CREATE (n:Contributor {name: 'x'})",
    "MATCH (n) DELETE n",
    "MATCH (n) DETACH DELETE n",
    "match (n) set n.score = 1",
    "MERGE (c:Component {name: 'cache'})",
    "MATCH (n) REMOVE n.embedding",
    "DROP INDEX commit_embedding",
    "MATCH (n) FOREACH (x IN [1] | CREATE ())",
    "LOAD CSV FROM 'file:///x.csv' AS row RETURN row",
    "CALL apoc.periodic.iterate('MATCH (n) RETURN n', 'DELETE n', {})",
    "CALL db.labels()",
    "SHOW USERS",
    "USE system MATCH (n) RETURN n",
    "MATCH (n) RETURN n; MATCH (m) DELETE m",
    "MATCH (n) RETURN n /* ok */ DELETE n",
    "   ",
])
def test_rejects_non_read_queries(query):
    assert check_read_only(query) is not None


@pytest.mark.parametrize("query", [
    "MATCH (c:Contributor)-[:AUTHORED]->(m:Commit) RETURN c.display_name, count(m)",
    # Forbidden words inside strings, comments, backticks or as parts of names are fine.
    "MATCH (m:Commit) WHERE m.message CONTAINS 'delete cache; create index' RETURN m.sha",
    'MATCH (m:Commit) WHERE m.message CONTAINS "MERGE branch" RETURN m.sha',
    "MATCH (m:Commit) // don't DELETE anything\nRETURN m.sha",
    "MATCH (m:Commit) /* SET nothing */ RETURN m.sha",
    "MATCH (m:Commit) WHERE NOT m.is_merge RETURN m.created_at, m.`delete`",
    "MATCH (n) RETURN n.set, $merge",
    "MATCH (c:Component) CALL { WITH c MATCH (c)<-[:BELONGS_TO]-(f) RETURN count(f) AS files } RETURN c.name, files",
    "MATCH (n) RETURN n;",  # single trailing semicolon is tolerated
])
def test_allows_read_queries(query):
    assert check_read_only(query) is None


# --- LIMIT enforcement ----------------------------------------------------------

def test_appends_limit_when_missing():
    assert enforce_limit("MATCH (n) RETURN n", 50) == "MATCH (n) RETURN n\nLIMIT 50"


def test_appended_limit_survives_trailing_comment():
    assert enforce_limit("MATCH (n) RETURN n // all nodes", 50).endswith("\nLIMIT 50")


def test_keeps_smaller_limit():
    assert enforce_limit("MATCH (n) RETURN n LIMIT 5", 50) == "MATCH (n) RETURN n LIMIT 5"


def test_clamps_larger_limit():
    assert enforce_limit("MATCH (n) RETURN n ORDER BY n.x LIMIT 5000", 50) == "MATCH (n) RETURN n ORDER BY n.x LIMIT 50"


def test_leaves_parameter_limit_alone():
    assert enforce_limit("MATCH (n) RETURN n LIMIT $k", 50) == "MATCH (n) RETURN n LIMIT $k"


def test_limit_inside_subquery_or_string_does_not_count():
    q = "MATCH (c) CALL { WITH c MATCH (c)--(x) RETURN x LIMIT 3 } RETURN c, x"
    assert enforce_limit(q, 50).endswith("\nLIMIT 50")
    q = "MATCH (m) WHERE m.message = 'RETURN x LIMIT 1' RETURN m"
    assert enforce_limit(q, 50).endswith("\nLIMIT 50")


# --- run_cypher with a fake driver ----------------------------------------------

class FakeRecord:
    def __init__(self, data):
        self._data = data

    def data(self):
        return self._data


class FakeResult:
    def __init__(self, columns, rows):
        self._columns, self._rows = columns, rows

    def keys(self):
        return self._columns

    def fetch(self, n):
        return [FakeRecord(r) for r in self._rows[:n]]


class FakeTx:
    def __init__(self, driver):
        self._driver = driver

    def run(self, query, params):
        self._driver.ran.append((query, params))
        return FakeResult(self._driver.columns, self._driver.rows)


class FakeSession:
    def __init__(self, driver):
        self._driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_read(self, work):
        self._driver.used_execute_read = True
        if self._driver.error:
            raise self._driver.error
        return work(FakeTx(self._driver))


class FakeDriver:
    def __init__(self, columns=(), rows=(), error=None):
        self.columns, self.rows, self.error = list(columns), list(rows), error
        self.ran, self.session_kwargs, self.used_execute_read = [], None, False

    def session(self, **kwargs):
        self.session_kwargs = kwargs
        return FakeSession(self)


class FakeDate:
    def iso_format(self):
        return "2026-09-30"


def test_success_returns_rows_in_read_transaction():
    driver = FakeDriver(columns=["name", "commits", "last"], rows=[{"name": "ada", "commits": 12, "last": FakeDate()}])
    result = run_cypher("MATCH (c:Contributor) WHERE c.name = $n RETURN c.name AS name", {"n": "ada"}, driver=driver)

    assert result.ok and result.error is None
    assert result.columns == ["name", "commits", "last"]
    assert result.rows == [{"name": "ada", "commits": 12, "last": "2026-09-30"}]
    assert result.truncated is False
    assert driver.session_kwargs["default_access_mode"] == READ_ACCESS
    assert driver.used_execute_read
    assert driver.ran == [(result.query, {"n": "ada"})]
    assert result.query.endswith("LIMIT 100")
    result.model_dump_json()  # must be serializable for the API


def test_truncates_to_max_rows():
    driver = FakeDriver(columns=["i"], rows=[{"i": i} for i in range(10)])
    result = run_cypher("MATCH (n) RETURN n.i AS i", driver=driver, max_rows=3)
    assert result.ok and result.truncated
    assert result.rows == [{"i": 0}, {"i": 1}, {"i": 2}]


def test_rejected_query_never_reaches_database():
    driver = FakeDriver()
    result = run_cypher("MATCH (n) DETACH DELETE n", driver=driver)
    assert not result.ok
    assert result.error.kind == "rejected"
    assert driver.session_kwargs is None


def _server_error(code, message="boom"):
    return Neo4jError._hydrate_neo4j(code=code, message=message)


@pytest.mark.parametrize("error, kind", [
    (_server_error("Neo.ClientError.Statement.SyntaxError", "Invalid input 'RETRN'"), "syntax"),
    (_server_error("Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration"), "timeout"),
    (_server_error("Neo.ClientError.Statement.AccessMode", "Writing in read access mode not allowed"), "rejected"),
    (_server_error("Neo.ClientError.Security.Forbidden"), "rejected"),
    (_server_error("Neo.ClientError.Statement.TypeError"), "database"),
    (ServiceUnavailable("Unable to connect"), "connection"),
    (AuthError("bad credentials"), "connection"),
    (ValueError("our bug"), "internal"),
])
def test_errors_become_structured_failures(error, kind):
    result = run_cypher("MATCH (n) RETURN n", driver=FakeDriver(error=error))
    assert not result.ok
    assert result.error.kind == kind
    assert result.error.message
    assert result.rows == []


LOGIN_VARS = ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD", "NEO4J_READONLY_USER", "NEO4J_READONLY_PASSWORD")


@pytest.fixture
def no_login(monkeypatch):
    """No Neo4j settings and no cached driver, before and after the test."""
    from retrieval import cypher_runner

    cypher_runner.get_readonly_driver.cache_clear()
    for var in LOGIN_VARS:
        monkeypatch.delenv(var, raising=False)
    yield
    cypher_runner.get_readonly_driver.cache_clear()


@pytest.fixture
def logins(no_login, monkeypatch):
    """Records the login each new driver is given, instead of connecting."""
    from retrieval import cypher_runner

    used = []
    monkeypatch.setattr(cypher_runner.GraphDatabase, "driver", lambda uri, auth, **kwargs: used.append(auth) or object())
    monkeypatch.setenv("NEO4J_URI", "bolt://localhost:7687")
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", "normal-password")
    return used


def test_missing_config_is_a_connection_failure(no_login):
    result = run_cypher("MATCH (n) RETURN n")
    assert result.error.kind == "connection"
    assert "NEO4J_URI" in result.error.message


def test_the_normal_login_is_used_when_no_read_only_login_is_set(logins):
    from retrieval.cypher_runner import get_readonly_driver

    get_readonly_driver()
    assert logins == [("neo4j", "normal-password")]


def test_a_read_only_login_is_used_when_set(logins, monkeypatch):
    from retrieval.cypher_runner import get_readonly_driver

    monkeypatch.setenv("NEO4J_READONLY_USER", "ci_reader")
    monkeypatch.setenv("NEO4J_READONLY_PASSWORD", "reader-password")
    get_readonly_driver()
    assert logins == [("ci_reader", "reader-password")]


def test_half_a_read_only_login_is_an_error_not_the_normal_login(logins, monkeypatch):
    monkeypatch.setenv("NEO4J_READONLY_USER", "ci_reader")
    result = run_cypher("MATCH (n) RETURN n")
    assert result.error.kind == "connection"
    assert "NEO4J_READONLY_PASSWORD" in result.error.message
    assert logins == []


# --- Optional: real Neo4j ---------------------------------------------------------

@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1",
                    reason="needs a running Neo4j; set RUN_NEO4J_TESTS=1")
def test_real_server_blocks_write_that_slips_past_layer_1(local_env):
    """Layer 2 check: bypass the string filter and confirm Neo4j itself refuses the write.

    Uses whatever login the runner picks: on Community edition that's the normal one,
    which can write, so this shows the read transaction alone blocks it.
    """
    from retrieval import cypher_runner

    cypher_runner.get_readonly_driver.cache_clear()
    original = cypher_runner.check_read_only
    cypher_runner.check_read_only = lambda q: None
    try:
        result = run_cypher("CREATE (:ShouldNotExist) RETURN 1 AS x")
    finally:
        cypher_runner.check_read_only = original
        cypher_runner.get_readonly_driver.cache_clear()
    assert not result.ok
    assert result.error.kind == "rejected"
