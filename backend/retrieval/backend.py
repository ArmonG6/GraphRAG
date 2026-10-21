"""Which data the retrieval functions read.

RETRIEVAL_BACKEND:
  "stub"   (default) the fake acme/shop repository in stub_data.py; no database needed
  "neo4j"  the team's real graph in Neo4j (NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD)

The setting is read on every call, so tests can switch it with monkeypatch.
"""

import os
from functools import lru_cache

from neo4j import Driver, GraphDatabase

BACKENDS = ("stub", "neo4j")


def retrieval_backend() -> str:
    value = (os.environ.get("RETRIEVAL_BACKEND") or "stub").strip().lower()
    if value not in BACKENDS:
        raise ValueError(f"RETRIEVAL_BACKEND must be one of {BACKENDS}, got {value!r}.")
    return value


def use_neo4j() -> bool:
    return retrieval_backend() == "neo4j"


@lru_cache(maxsize=1)
def get_graph_driver() -> Driver:
    """Shared Neo4j driver for retrieval, from NEO4J_URI / NEO4J_USERNAME / NEO4J_PASSWORD."""
    missing = [v for v in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD") if not os.environ.get(v)]
    if missing:
        raise RuntimeError(f"RETRIEVAL_BACKEND is neo4j but these settings are missing: {', '.join(missing)}")
    return GraphDatabase.driver(
        os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"])
    )
