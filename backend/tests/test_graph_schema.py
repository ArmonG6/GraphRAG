"""The graph schema the LLM writes Cypher against must match the real graph.

The first tests check the description on its own. The live tests compare it with Neo4j
(set RUN_NEO4J_TESTS=1, with todocheck loaded and scored): everything described must exist,
and everything in the graph must be described, so a loader change can't leave it stale.
"""

import os

import pytest

from app.llm import agent_tools
from app.llm.graph_schema import GRAPH_SCHEMA, NODES, RELATIONSHIPS

DESCRIBED_LABELS = {node.label for node in NODES} | {label for node in NODES for label in node.sublabels}
DESCRIBED_TYPES = {rel.type for rel in RELATIONSHIPS}

live = pytest.mark.skipif(os.environ.get("RUN_NEO4J_TESTS") != "1",
                          reason="needs Neo4j with todocheck data and expertise scores; set RUN_NEO4J_TESTS=1")


def test_every_relationship_connects_described_nodes():
    labels = {node.label for node in NODES}
    for rel in RELATIONSHIPS:
        assert rel.source in labels and rel.target in labels, rel


def test_schema_text_shows_every_node_and_relationship():
    for node in NODES:
        assert f"(:{node.label} {{" in GRAPH_SCHEMA
    for rel in RELATIONSHIPS:
        assert f"({rel.source})-[:{rel.type}" in GRAPH_SCHEMA


def test_schema_warns_about_counting_reviews():
    # REVIEWED has one link per review event, including on people's own PRs: 151 links for
    # Preslav, but 144 reviews spread over 49 other people's PRs.
    assert "count DISTINCT pull requests" in GRAPH_SCHEMA
    assert "WHERE NOT (p)-[:OPENED]->(pr)" in GRAPH_SCHEMA


def test_schema_names_nothing_from_the_old_description():
    # Names from the earlier design that never made it into the graph. display_name and PART_OF
    # are not on the list: the Jira projection really does store display names and parent links.
    for stale in ("github_login", "is_excluded", "is_merge", "pr_key", "file_key",
                  "path_prefix", ":Issue", ":Symbol", ":Identity", "INCLUDES", "CLOSES"):
        assert stale not in GRAPH_SCHEMA, stale


def test_run_cypher_tool_describes_the_schema():
    assert GRAPH_SCHEMA in agent_tools.run_cypher.description


# --- Against the real graph -------------------------------------------------------------

@pytest.fixture
def session(local_env):
    from retrieval.backend import get_graph_driver

    driver = get_graph_driver()
    with driver.session() as s:
        yield s


@live
def test_every_label_and_relationship_type_in_the_graph_is_described(session):
    labels = {r["label"] for r in session.run("CALL db.labels()")}
    types = {r["relationshipType"] for r in session.run("CALL db.relationshipTypes()")}
    assert labels - DESCRIBED_LABELS == set(), "add these labels to app/llm/graph_schema.py"
    assert types - DESCRIBED_TYPES == set(), "add these relationship types to app/llm/graph_schema.py"


@live
def test_every_described_node_property_exists(session):
    found: dict[str, set[str]] = {}
    for r in session.run("CALL db.schema.nodeTypeProperties()"):
        for label in r["nodeLabels"]:
            found.setdefault(label, set()).add(r["propertyName"])
    for node in NODES:
        missing = set(node.properties) - found.get(node.label, set())
        assert not missing, f"{node.label} has no {sorted(missing)}"


@live
def test_every_described_relationship_exists(session):
    for rel in RELATIONSHIPS:
        # Labels and types are our own constants, never user input.
        query = f"RETURN EXISTS {{ MATCH (:{rel.source})-[:{rel.type}]->(:{rel.target}) }} AS ok"
        assert session.run(query).single()["ok"], f"no ({rel.source})-[:{rel.type}]->({rel.target}) in the graph"


@live
def test_every_described_relationship_property_exists(session):
    found: dict[str, set[str]] = {}
    for r in session.run("CALL db.schema.relTypeProperties()"):
        found.setdefault(r["relType"].strip(":`"), set()).add(r["propertyName"])
    for rel in RELATIONSHIPS:
        missing = set(rel.properties) - found.get(rel.type, set())
        assert not missing, f"{rel.type} has no {sorted(missing)}"
