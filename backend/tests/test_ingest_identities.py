"""Name matching links a commit to an account only when its author name points to exactly one."""

import os
from pathlib import Path

import pytest

from ingestion import ingest

SCHEMA = Path(__file__).resolve().parents[1] / "ingestion" / "schema.sql"

# label, repository, git author name, linked account (None: GitHub couldn't link the email)
COMMITS = [
    ("ada-linked", 1, "Ada Park", 10),
    ("ada-work-email", 1, "Ada Park", None),
    ("sam-1", 1, "Sam Lee", 11),
    ("sam-2", 1, "Sam Lee", 12),  # a different person with the same name
    ("sam-work-email", 1, "Sam Lee", None),
    ("ada-other-repo", 2, "Ada Park", None),
]


@pytest.fixture
def cur():
    """A cursor on a throwaway database with the real schema, dropped afterwards."""
    import psycopg2

    base, scratch = os.environ["PG_DSN"].rsplit("/", 1)[0], "rag_db_identity_test"
    admin = psycopg2.connect(base + "/postgres")
    admin.autocommit = True
    with admin.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {scratch}")
        c.execute(f"CREATE DATABASE {scratch}")
    conn = psycopg2.connect(f"{base}/{scratch}")
    try:
        with conn.cursor() as c:
            c.execute(SCHEMA.read_text(encoding="utf-8"))
            yield c
    finally:
        conn.close()
        with admin.cursor() as c:
            c.execute(f"DROP DATABASE IF EXISTS {scratch}")
        admin.close()


@pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1" or not os.environ.get("PG_DSN"),
                    reason="needs Postgres; set RUN_DB_TESTS=1 and PG_DSN (a throwaway database is used)")
def test_unlinked_commits_borrow_the_account_of_their_author_name(cur):
    cur.execute("INSERT INTO users (id, login) VALUES (1, 'owner'), (10, 'ada'), (11, 'sam'), (12, 'samlee')")
    cur.execute("INSERT INTO repositories (id, owner_id, name, full_name) VALUES (1, 1, 'r', 'owner/r'), (2, 1, 's', 'owner/s')")
    for i, (label, repo, name, account) in enumerate(COMMITS):
        cur.execute("INSERT INTO commits (repository_id, sha, message, author_name, author_id) VALUES (%s, %s, %s, %s, %s)",
                    (repo, f"{i:040x}", label, name, account))

    assert ingest.resolve_identities(cur, 1) == 1

    cur.execute("SELECT message, author_id FROM commits")
    assert dict(cur.fetchall()) == {
        "ada-linked": 10,
        "ada-work-email": 10,    # "Ada Park" has one account in this repo: linked
        "sam-1": 11,             # already linked commits keep their account
        "sam-2": 12,
        "sam-work-email": None,  # "Sam Lee" has two accounts: could be either, so left alone
        "ada-other-repo": None,  # only links from the same repository are used
    }
