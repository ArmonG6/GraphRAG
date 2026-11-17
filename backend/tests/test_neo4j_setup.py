import os

import pytest

from ingestion import neo4j_setup
from ingestion.neo4j_setup import (
    INDEX_NAME,
    PR_INDEX_NAME,
    PR_LABEL,
    IndexMismatchError,
    create_index_cypher,
    ensure_vector_index,
)


# --- A pretend Neo4j driver ------------------------------------------------------------

class FakeRecord:
    def __init__(self, data):
        self._data = data

    def data(self):
        return self._data


class FakeResult:
    def __init__(self, record=None):
        self._record = record

    def single(self):
        return FakeRecord(self._record) if self._record is not None else None

    def consume(self):
        return None


class FakeSession:
    def __init__(self, driver):
        self.driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, **params):
        self.driver.queries.append((" ".join(query.split()), params))
        if "SHOW VECTOR INDEXES" in query:
            if self.driver.by_name is not None:
                return FakeResult(self.driver.by_name.get(params["name"]))
            return FakeResult(self.driver.existing)
        if query.lstrip().startswith("MATCH"):
            return FakeResult(self.driver.counts)
        return FakeResult()


class FakeDriver:
    def __init__(self, existing=None, counts=None, by_name=None):
        self.existing = existing  # the index every lookup finds, or
        self.by_name = by_name    # the indexes that exist, by name
        self.counts = counts or {"nodes": 184, "with_embedding": 184, "wrong_size": 0}
        self.queries = []

    def session(self, **kwargs):
        return FakeSession(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def existing_index(dims=1536, labels=("Commit",), props=("embedding",), similarity="COSINE"):
    return {"labelsOrTypes": list(labels), "properties": list(props), "state": "ONLINE",
            "options": {"indexConfig": {"vector.dimensions": dims, "vector.similarity_function": similarity}}}


# --- Tests ------------------------------------------------------------------------------

def test_create_cypher_uses_the_configured_size():
    cypher = create_index_cypher(1536)
    assert "CREATE VECTOR INDEX `commit_embedding` IF NOT EXISTS FOR (n:`Commit`) ON n.`embedding`" in cypher
    assert "`vector.dimensions`: 1536" in cypher and "'cosine'" in cypher


def test_create_cypher_for_the_pull_request_index():
    cypher = create_index_cypher(1536, PR_INDEX_NAME, PR_LABEL)
    assert ("CREATE VECTOR INDEX `pull_request_embedding` IF NOT EXISTS FOR (n:`PullRequest`) ON n.`embedding`"
            in cypher)


def test_creates_the_index_when_missing_then_waits_and_counts():
    driver, lines = FakeDriver(existing=None), []
    counts = ensure_vector_index(driver, 1536, out=lines.append)
    queries = [q for q, _ in driver.queries]
    assert any(q.startswith("CREATE VECTOR INDEX") for q in queries)
    assert any(q.startswith("CALL db.awaitIndex") for q in queries)
    assert counts == {"nodes": 184, "with_embedding": 184, "wrong_size": 0}
    assert lines[0].startswith("Created vector index 'commit_embedding'")
    assert "Index is ONLINE" in lines[-1]


def test_matching_existing_index_is_left_alone():
    driver, lines = FakeDriver(existing=existing_index()), []
    ensure_vector_index(driver, 1536, out=lines.append)
    assert not any(q.startswith("CREATE") for q, _ in driver.queries)
    assert "already exists and matches" in lines[0]


@pytest.mark.parametrize("index, message", [
    (existing_index(dims=384), "its size is 384, but EMBEDDING_DIMENSIONS is 1536"),
    (existing_index(labels=("PullRequest",)), "not Commit.embedding"),
    (existing_index(similarity="EUCLIDEAN"), "EUCLIDEAN similarity"),
])
def test_mismatched_existing_index_is_an_error(index, message):
    driver = FakeDriver(existing=index)
    with pytest.raises(IndexMismatchError, match=message):
        ensure_vector_index(driver, 1536, out=lambda line: None)
    assert not any(q.startswith("CREATE") for q, _ in driver.queries)


def test_wrong_size_embeddings_are_reported():
    driver, lines = FakeDriver(counts={"nodes": 10, "with_embedding": 10, "wrong_size": 3}), []
    ensure_vector_index(driver, 1536, out=lines.append)
    assert "wrong size (not searchable): 3" in lines[-2]
    assert lines[-1].startswith("Warning")


def run_main(monkeypatch, driver):
    monkeypatch.setattr(neo4j_setup, "load_local_env", lambda: False)
    for name in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"):
        monkeypatch.setenv(name, "stand-in")
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    monkeypatch.setattr(neo4j_setup.GraphDatabase, "driver", lambda uri, auth: driver)
    return neo4j_setup.main()


def test_main_sets_up_the_commit_and_pull_request_indexes(monkeypatch):
    driver = FakeDriver(by_name={})
    assert run_main(monkeypatch, driver) == 0
    created = [q.split("`")[1] for q, _ in driver.queries if q.startswith("CREATE VECTOR INDEX")]
    assert created == ["commit_embedding", "pull_request_embedding"]
    counted = [params["label"] for q, params in driver.queries if q.startswith("MATCH")]
    assert counted == ["Commit", "PullRequest"]


def test_main_still_sets_up_the_pull_request_index_when_the_commit_index_is_wrong(monkeypatch, capsys):
    driver = FakeDriver(by_name={"commit_embedding": existing_index(dims=384)})
    assert run_main(monkeypatch, driver) == 1
    assert "embed_summaries --redo" in capsys.readouterr().err
    created = [q.split("`")[1] for q, _ in driver.queries if q.startswith("CREATE VECTOR INDEX")]
    assert created == ["pull_request_embedding"]


# --- Optional: against a real Neo4j, using a separate throwaway index and label -------

@pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1" or not os.environ.get("NEO4J_URI"),
                    reason="needs Neo4j; set RUN_NEO4J_TESTS=1 and NEO4J_* settings")
def test_against_a_real_neo4j():
    from neo4j import GraphDatabase

    name, label = "test_tmp_embedding_index", "TestTmpEmbedding"
    auth = (os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"])
    with GraphDatabase.driver(os.environ["NEO4J_URI"], auth=auth) as driver:
        try:
            with driver.session() as s:
                s.run(f"CREATE (:{label} {{embedding: [0.1, 0.2, 0.3]}}), (:{label} {{embedding: [1.0, 0.0]}})").consume()
            counts = ensure_vector_index(driver, 3, name=name, label=label, out=lambda line: None)
            assert counts == {"nodes": 2, "with_embedding": 2, "wrong_size": 1}
            ensure_vector_index(driver, 3, name=name, label=label, out=lambda line: None)  # second run: no error
            with pytest.raises(IndexMismatchError):
                ensure_vector_index(driver, 4, name=name, label=label, out=lambda line: None)
            with driver.session() as s:
                hits = s.run(f"CALL db.index.vector.queryNodes('{name}', 1, [0.1, 0.2, 0.3]) YIELD node, score "
                             "RETURN score").single()
                assert hits["score"] > 0.99
        finally:
            with driver.session() as s:
                s.run(f"DROP INDEX `{name}` IF EXISTS").consume()
                s.run(f"MATCH (n:{label}) DELETE n").consume()
