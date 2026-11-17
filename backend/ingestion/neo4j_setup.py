"""Neo4j setup for semantic search: the vector indexes on Commit.embedding and PullRequest.embedding.

Run from the backend/ folder (settings from backend/.env: NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD):

    python -m ingestion.neo4j_setup

Safe to run more than once. Each index's size must match the embedding model
(EMBEDDING_DIMENSIONS, default 1536): an existing index with a different size,
or on a different label or property, is reported as an error instead of
quietly producing wrong search results. Neo4j skips vectors of the wrong length
when indexing, so the run also counts nodes whose embedding has the wrong size.
"""

import os
import sys
from collections.abc import Callable

from neo4j import Driver, GraphDatabase

from app.config import load_local_env
from app.llm.embedding_provider import DEFAULT_DIMENSIONS

INDEX_NAME = "commit_embedding"
LABEL = "Commit"
PR_INDEX_NAME = "pull_request_embedding"
PR_LABEL = "PullRequest"
PROPERTY = "embedding"
INDEXES = ((INDEX_NAME, LABEL), (PR_INDEX_NAME, PR_LABEL))  # (name, label) of every index search uses
SIMILARITY = "cosine"
WAIT_SECONDS = 120


class IndexMismatchError(RuntimeError):
    """An index with our name exists but does not match what search needs."""


def create_index_cypher(dimensions: int, name: str = INDEX_NAME, label: str = LABEL, prop: str = PROPERTY) -> str:
    return (
        f"CREATE VECTOR INDEX `{name}` IF NOT EXISTS FOR (n:`{label}`) ON n.`{prop}` "
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {int(dimensions)}, "
        f"`vector.similarity_function`: '{SIMILARITY}'}}}}"
    )


FIND_INDEX = """
SHOW VECTOR INDEXES YIELD name, labelsOrTypes, properties, options, state
WHERE name = $name
RETURN labelsOrTypes, properties, options, state
"""

COUNT_EMBEDDINGS = """
MATCH (n) WHERE $label IN labels(n)
RETURN count(n) AS nodes,
       count(n[$prop]) AS with_embedding,
       count(CASE WHEN n[$prop] IS NOT NULL AND size(n[$prop]) <> $dims THEN 1 END) AS wrong_size
"""


def _check_existing(found: dict, dimensions: int, name: str, label: str, prop: str) -> None:
    config = (found.get("options") or {}).get("indexConfig") or {}
    problems = []
    if found.get("labelsOrTypes") != [label] or found.get("properties") != [prop]:
        problems.append(f"it indexes {found.get('labelsOrTypes')}.{found.get('properties')}, not {label}.{prop}")
    if config.get("vector.dimensions") != dimensions:
        problems.append(f"its size is {config.get('vector.dimensions')}, but EMBEDDING_DIMENSIONS is {dimensions}")
    if config.get("vector.similarity_function", SIMILARITY).lower() != SIMILARITY:
        problems.append(f"it uses {config.get('vector.similarity_function')} similarity, not {SIMILARITY}")
    if problems:
        raise IndexMismatchError(
            f"Vector index '{name}' already exists but " + "; ".join(problems) + ". "
            f"If the embedding model changed, re-embed the summaries (python -m ingestion.embed_summaries "
            f"--redo), then drop the old index (DROP INDEX `{name}`) and run this setup again."
        )


def ensure_vector_index(
    driver: Driver,
    dimensions: int,
    *,
    name: str = INDEX_NAME,
    label: str = LABEL,
    prop: str = PROPERTY,
    out: Callable[[str], None] = print,
) -> dict:
    """Create the vector index if missing, check it if present, wait until it is ONLINE, and report coverage."""
    with driver.session() as session:
        found = session.run(FIND_INDEX, name=name).single()
        if found is None:
            session.run(create_index_cypher(dimensions, name, label, prop)).consume()
            out(f"Created vector index '{name}' on :{label}({prop}): {dimensions} dimensions, {SIMILARITY}.")
        else:
            _check_existing(found.data(), dimensions, name, label, prop)
            out(f"Vector index '{name}' already exists and matches ({dimensions} dimensions, {SIMILARITY}).")
        session.run("CALL db.awaitIndex($name, $timeout)", name=name, timeout=WAIT_SECONDS).consume()
        counts = session.run(COUNT_EMBEDDINGS, label=label, prop=prop, dims=dimensions).single().data()
    out(f"Index is ONLINE. {label} nodes: {counts['nodes']}; with an embedding: {counts['with_embedding']}; "
        f"wrong size (not searchable): {counts['wrong_size']}.")
    if counts["wrong_size"]:
        out("Warning: some embeddings have the wrong size; re-embed them with the current model "
            "(python -m ingestion.embed_summaries --redo).")
    return counts


def main() -> int:
    load_local_env()
    missing = [v for v in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD") if not os.environ.get(v)]
    if missing:
        print(f"Missing settings in backend/.env: {', '.join(missing)}", file=sys.stderr)
        return 2
    dimensions = int(os.environ.get("EMBEDDING_DIMENSIONS") or DEFAULT_DIMENSIONS)
    auth = (os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"])
    status = 0
    with GraphDatabase.driver(os.environ["NEO4J_URI"], auth=auth) as driver:
        for name, label in INDEXES:
            try:
                ensure_vector_index(driver, dimensions, name=name, label=label)
            except IndexMismatchError as exc:  # report it, and still set up the other index
                print(exc, file=sys.stderr)
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
