#!/usr/bin/env python3
"""
sync_jira_graph.py - Project the Jira Postgres schema (jira, jira_schema.sql) into Neo4j.

Postgres is the source of truth; Neo4j is a rebuildable graph projection. Every write is a
MERGE keyed on `pg_id`, so you can re-run it any time, and the GitHub projection
(sync_github_graph.py) can be re-run independently.

Graph model (matches the header of jira_schema.sql)
  Nodes           (:JiraUser) (:JiraProject) (:JiraIssue) (:JiraBoard) (:JiraSprint)
                  key: pg_id = the table's uid (a Jira account id for JiraUser)
  Relationships   (:JiraIssue)-[:IN]->(:JiraProject)
                  (:JiraIssue)-[:PART_OF]->(:JiraIssue)              parent (epic / subtask)
                  (:JiraUser)-[:REPORTED]->(:JiraIssue)
                  (:JiraUser)-[:ASSIGNED_TO]->(:JiraIssue)
                  (:JiraUser)-[:CREATED]->(:JiraIssue)
                  (:JiraUser)-[:COMMENTED_ON]->(:JiraIssue)
                  (:JiraUser)-[:CHANGED {field, from, to}]->(:JiraIssue)
                  (:JiraUser)-[:LOGGED {seconds}]->(:JiraIssue)
                  (:JiraIssue)-[:IN_SPRINT]->(:JiraSprint)
                  (:JiraSprint)-[:ON]->(:JiraBoard)
                  (:JiraBoard)-[:FOR]->(:JiraProject)
                  (:JiraUser)-[:SAME_PERSON_AS]->(:User)             email match, both sources
                  (:Commit)-[:REFERENCES]->(:JiraIssue)              issue key in the commit message

SAME_PERSON_AS is what joins the two halves of the graph: Jira only returns an email
address when the person's privacy settings allow it, so a Jira user without one stays a
Jira node with no link into the GitHub side. The same email match exists in Postgres as
the jira.user_github_commits view.

COMMENTED_ON, CHANGED and LOGGED are keyed on a relationship pg_id (the row's uid),
because one person comments on or changes the same issue many times and those must stay
separate edges. Bodies are stored on the edge, which is what answers "what did people say
about this issue".

Site: several Jira sites can share the database, so every Jira node carries its `site`.
A project, issue or sprint key alone is not unique across sites; pg_id is.

Setup
  pip install "psycopg[binary]" neo4j

Env vars (or .env): PG_DSN, NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD,
                    NEO4J_DATABASE (default "neo4j"). The Jira tables are in the `jira`
                    schema, and the email join needs the GitHub tables in `public`.

Usage
  python sync_jira_graph.py --dry-run            # counts, no changes
  python sync_jira_graph.py                      # full sync
  python sync_jira_graph.py --only issues        # refresh just issues and their edges
  python sync_jira_graph.py --wipe               # delete the Jira nodes first, then sync
"""

from __future__ import annotations

import argparse
import os
import sys

import psycopg
from neo4j import GraphDatabase
from psycopg import sql

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    from . import sync_github_graph as base
except ImportError:
    import sync_github_graph as base

# --------------------------------------------------------------------------- #
# Definitions
# --------------------------------------------------------------------------- #
# name -> (label, SELECT). The "id" column becomes pg_id; all other columns become properties.
NODE_STEPS = {
    "jira_users": (
        "JiraUser",
        # Accounts are site-independent in Jira, so a user is one node across sites.
        "SELECT account_id AS id, NULL::text AS site, display_name, email_address, "
        "account_type, active, avatar_url FROM jira.users",
    ),
    "jira_projects": (
        "JiraProject",
        "SELECT uid AS id, site, key, name, project_type, archived, url FROM jira.projects",
    ),
    "jira_issues": (
        "JiraIssue",
        "SELECT i.uid AS id, i.site, i.key, i.summary, i.priority, i.resolution, "
        "i.story_points, i.labels, i.due_date, i.created_at, i.updated_at, i.resolved_at, "
        "i.url, s.name AS status, t.name AS issue_type "
        "FROM jira.issues i "
        "LEFT JOIN jira.statuses s ON s.uid = i.status_uid "
        "LEFT JOIN jira.issue_types t ON t.uid = i.issue_type_uid",
    ),
    "jira_boards": (
        "JiraBoard",
        # jira_id as well as the name: a board is called whatever someone typed ("SCRUM board"),
        # so the name alone is not something a query can rely on.
        "SELECT uid AS id, site, jira_id, name, type FROM jira.boards",
    ),
    "jira_sprints": (
        "JiraSprint",
        # The sprint's number is only in its name ("SCRUM Sprint 2"); jira_id at least identifies
        # it exactly for anyone who has the id.
        "SELECT uid AS id, site, jira_id, name, state, goal, start_date, end_date, complete_date "
        "FROM jira.sprints",
    ),
}

# name -> (from_label, rel_type, to_label, SELECT). SELECT must return from_id and to_id;
# every other returned column becomes a relationship property.
REL_STEPS = {
    "jira_issue_in_project": (
        "JiraIssue", "IN", "JiraProject",
        "SELECT uid AS from_id, project_uid AS to_id FROM jira.issues",
    ),
    "jira_parent": (
        "JiraIssue", "PART_OF", "JiraIssue",
        "SELECT uid AS from_id, parent_uid AS to_id FROM jira.issues WHERE parent_uid IS NOT NULL",
    ),
    "jira_reported": (
        "JiraUser", "REPORTED", "JiraIssue",
        "SELECT reporter_id AS from_id, uid AS to_id FROM jira.issues WHERE reporter_id IS NOT NULL",
    ),
    "jira_assigned": (
        "JiraUser", "ASSIGNED_TO", "JiraIssue",
        "SELECT assignee_id AS from_id, uid AS to_id FROM jira.issues WHERE assignee_id IS NOT NULL",
    ),
    "jira_created": (
        "JiraUser", "CREATED", "JiraIssue",
        "SELECT creator_id AS from_id, uid AS to_id FROM jira.issues WHERE creator_id IS NOT NULL",
    ),
    "jira_commented": (
        "JiraUser", "COMMENTED_ON", "JiraIssue",
        "SELECT uid AS pg_id, author_id AS from_id, issue_uid AS to_id, body, "
        "created_at, updated_at FROM jira.issue_comments WHERE author_id IS NOT NULL",
    ),
    "jira_changed": (
        "JiraUser", "CHANGED", "JiraIssue",
        "SELECT uid AS pg_id, author_id AS from_id, issue_uid AS to_id, field, "
        "from_value AS \"from\", to_value AS \"to\", changed_at "
        "FROM jira.issue_changelog WHERE author_id IS NOT NULL",
    ),
    "jira_logged": (
        "JiraUser", "LOGGED", "JiraIssue",
        "SELECT uid AS pg_id, author_id AS from_id, issue_uid AS to_id, "
        "time_spent_seconds AS seconds, started_at FROM jira.worklogs "
        "WHERE author_id IS NOT NULL",
    ),
    "jira_issue_in_sprint": (
        "JiraIssue", "IN_SPRINT", "JiraSprint",
        "SELECT issue_uid AS from_id, sprint_uid AS to_id FROM jira.issue_sprints",
    ),
    "jira_sprint_on_board": (
        "JiraSprint", "ON", "JiraBoard",
        "SELECT uid AS from_id, board_uid AS to_id FROM jira.sprints",
    ),
    "jira_board_for_project": (
        "JiraBoard", "FOR", "JiraProject",
        "SELECT uid AS from_id, project_uid AS to_id FROM jira.boards "
        "WHERE project_uid IS NOT NULL",
    ),
    "jira_commit_mentions_issue": (
        "Commit", "REFERENCES", "JiraIssue",
        # A commit names the issue it is for by key ("PROJ-123" anywhere in the message).
        # Keys are unique across the Jira tables, so a key that matches no issue links nothing.
        "SELECT DISTINCT c.id AS from_id, i.uid AS to_id "
        "FROM public.commits c "
        "CROSS JOIN LATERAL regexp_matches(c.message, '\\m([A-Za-z][A-Za-z0-9_]*-[0-9]+)\\M', 'g') AS m(k) "
        "JOIN jira.issues i ON upper(i.key) = upper(m.k[1])",
    ),
    "jira_same_person": (
        "JiraUser", "SAME_PERSON_AS", "User",
        # The GitHub projection must have run first: it creates the :User nodes. Matching
        # goes through the commit emails GitHub reported, the same evidence as the
        # jira.user_github_commits view, never through the login name.
        "SELECT j.account_id AS from_id, u.id AS to_id "
        "FROM jira.users j "
        "JOIN public.commits c ON lower(c.author_email) = lower(j.email_address) "
        "JOIN public.users u ON u.id = c.author_id "
        "WHERE j.email_address IS NOT NULL "
        "GROUP BY j.account_id, u.id",
    ),
}

KEYED_RELS = {"jira_commented", "jira_changed", "jira_logged"}

# Steps that need the GitHub tables (public.commits, :Commit and :User nodes).
NEEDS_GITHUB = ("jira_same_person", "jira_commit_mentions_issue")

STEP_ORDER = list(NODE_STEPS) + list(REL_STEPS)

# pg_id uniqueness constraints (the MERGE key).
CONSTRAINTS = [
    ("JiraUser", "account_id"),
    ("JiraProject", "uid"),
    ("JiraIssue", "uid"),
    ("JiraBoard", "uid"),
    ("JiraSprint", "uid"),
]

# Extra indexes for retrieval.
INDEXES = [
    ("JiraProject", "key"),
    ("JiraIssue", "key"),
    ("JiraIssue", "site"),
    ("JiraUser", "email_address"),
]

# The full-text index retrieval/neo4j_issues.py searches issues with. The name is repeated in
# retrieval/neo4j_issues.py (ISSUE_INDEX), because it runs from backend/ and this from
# backend/ingestion/; tests/test_jira_issues.py checks the two agree.
ISSUE_INDEX = "jira_issue_text"
ISSUE_INDEX_PROPERTIES = ("summary", "description")

# Used only for --dry-run estimates: (description, count SQL)
COUNTS = {
    "nodes": (
        "SELECT (SELECT count(*) FROM jira.users) + (SELECT count(*) FROM jira.projects) "
        "+ (SELECT count(*) FROM jira.issues) + (SELECT count(*) FROM jira.boards) "
        "+ (SELECT count(*) FROM jira.sprints)"
    ),
    "rels": (
        "SELECT (SELECT count(*) FROM jira.issues) + (SELECT count(*) FROM jira.issues "
        "WHERE parent_uid IS NOT NULL) + (SELECT count(*) FROM jira.issues WHERE reporter_id IS NOT NULL) "
        "+ (SELECT count(*) FROM jira.issues WHERE assignee_id IS NOT NULL) "
        "+ (SELECT count(*) FROM jira.issues WHERE creator_id IS NOT NULL) "
        "+ (SELECT count(*) FROM jira.issue_comments WHERE author_id IS NOT NULL) "
        "+ (SELECT count(*) FROM jira.issue_changelog WHERE author_id IS NOT NULL) "
        "+ (SELECT count(*) FROM jira.worklogs WHERE author_id IS NOT NULL) "
        "+ (SELECT count(*) FROM jira.issue_sprints) + (SELECT count(*) FROM jira.sprints) "
        "+ (SELECT count(*) FROM jira.boards WHERE project_uid IS NOT NULL)"
    ),
}


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
def ensure_schema(session):
    """Create the pg_id constraints and retrieval indexes. Safe to re-run."""
    for label, prop in CONSTRAINTS:
        session.run(
            f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:{base.q(label)}) "
            f"REQUIRE n.{base.q(prop)} IS UNIQUE"
        )
    for label, prop in INDEXES:
        session.run(
            f"CREATE INDEX IF NOT EXISTS FOR (n:{base.q(label)}) ON (n.{base.q(prop)})"
        )
    # One index over the issues' words, which is how a topic question finds one.
    properties = ", ".join(f"n.{base.q(prop)}" for prop in ISSUE_INDEX_PROPERTIES)
    session.run(
        f"CREATE FULLTEXT INDEX {base.q(ISSUE_INDEX)} IF NOT EXISTS "
        f"FOR (n:{base.q('JiraIssue')}) ON EACH [{properties}]"
    )


def sync_all(conn, session, steps, batch=1000):
    """Run the named steps against the jira schema. Returns the total rows written."""
    total = 0
    steps = [step for step in steps if step in STEP_ORDER]
    for name in STEP_ORDER:
        if name not in steps:
            continue
        if name in NODE_STEPS:
            base.sync_nodes(conn, session, name, batch, steps=NODE_STEPS)
        else:
            base.sync_rels(conn, session, name, batch, steps=REL_STEPS, keyed_rels=KEYED_RELS)
        total += 1
    return total


def main():
    ap = argparse.ArgumentParser(description="Sync the Jira Postgres schema into Neo4j.")
    ap.add_argument("--only", help=f"comma-separated steps. Choices: {', '.join(STEP_ORDER)}")
    ap.add_argument("--batch-size", type=int, default=1000)
    ap.add_argument("--wipe", action="store_true",
                    help="delete the Jira nodes (not the GitHub ones) before syncing")
    ap.add_argument("--dry-run", action="store_true", help="show counts and exit")
    args = ap.parse_args()

    def need(var: str) -> str:
        val = os.environ.get(var)
        if not val:
            sys.exit(f"Missing required environment variable: {var}")
        return val

    steps = STEP_ORDER
    if args.only:
        steps = [s.strip() for s in args.only.split(",") if s.strip()]
        bad = [s for s in steps if s not in STEP_ORDER]
        if bad:
            sys.exit(f"Unknown step(s): {', '.join(bad)}. Choices: {', '.join(STEP_ORDER)}")
        steps = [s for s in STEP_ORDER if s in steps]  # nodes before relationships

    with psycopg.connect(need("PG_DSN")) as conn:
        conn.execute(sql.SQL("SET search_path TO jira, public"))

        with conn.cursor() as cur:
            nodes = cur.execute(COUNTS["nodes"]).fetchone()[0]
            rels = cur.execute(COUNTS["rels"]).fetchone()[0]
            sites = cur.execute("SELECT DISTINCT site FROM jira.projects ORDER BY site").fetchall()
            emails = cur.execute(
                "SELECT count(*) FROM jira.users WHERE email_address IS NOT NULL"
            ).fetchone()[0]
            users = cur.execute("SELECT count(*) FROM jira.users").fetchone()[0]
            has_github = cur.execute(
                "SELECT to_regclass('public.commits') IS NOT NULL"
            ).fetchone()[0]

        skipped = []
        if not has_github:
            # A Jira-only database: there are no commits or GitHub people to link to.
            steps = [s for s in steps if s not in NEEDS_GITHUB]
            skipped.append(", ".join(NEEDS_GITHUB) + " (no public.commits: run the GitHub ingestion first)")

        print(f"Jira schema 'jira': ~{nodes:,} nodes, ~{rels:,} relationships to create")
        print(f"  sites: {', '.join(row[0] for row in sites) or '(none)'}")
        print(f"  users with an email address: {emails:,} of {users:,} "
              f"(only those can link to a GitHub account)")
        for note in skipped:
            print(f"  skipped: {note}")
        if args.dry_run:
            return

        driver = GraphDatabase.driver(
            need("NEO4J_URI"), auth=(need("NEO4J_USERNAME"), need("NEO4J_PASSWORD"))
        )
        driver.verify_connectivity()

        with driver, driver.session(database=os.environ.get("NEO4J_DATABASE", "neo4j")) as session:
            if args.wipe:
                print("Deleting the Jira nodes (the GitHub nodes stay)...")
                session.run(
                    "MATCH (n) WHERE n:JiraUser OR n:JiraProject OR n:JiraIssue "
                    "OR n:JiraBoard OR n:JiraSprint "
                    "CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS"
                )
            ensure_schema(session)
            print(f"Syncing {len(steps)} step(s) at batch size {args.batch_size}...")
            sync_all(conn, session, steps, args.batch_size)
        print("Done.")


if __name__ == "__main__":
    main()
