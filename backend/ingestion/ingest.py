# pip install pandas pydriller psycopg2-binary requests
#
# Populates the rag_db tables defined in schema.sql from a GitHub repo.
#
# PyDriller supplies commits, parents, files and patches from a local clone.
# It has no GitHub ids, so the GitHub REST API supplies the users,
# repository metadata, contributors and commit -> author account links.
#
# Run (from this folder):
#   export PGPASSWORD=postgres       # or rely on ~/.pgpass
#   env -u GITHUB_TOKEN python ingest.py                                  # uses OWNER / REPO below
#   env -u GITHUB_TOKEN python ingest.py --repo owner/name --since 2026-09-01
#
# Or let run.py do ingest + enrich in one command: python run.py --repo owner/name
#
# Notes:
#   - Postgres is expected on localhost:5433 (see DB below and USAGE.md).
#   - In a GitHub Codespace the built-in GITHUB_TOKEN is rejected by the API (401),
#     so run with `env -u GITHUB_TOKEN` (60 API requests/hour), or export your own
#     personal access token as GITHUB_TOKEN for 5000 requests/hour.
#   - Set OWNER / REPO / SINCE / TO below. SINCE = None means full history.
#   - Switching to a different repo? Reload schema.sql first so repos don't mix.
#
# Safe to re-run: every insert is an upsert, and llm_data is never overwritten.
#
# Identity resolution: at the end of the run, commits whose email isn't linked to a
# GitHub account (author_id NULL) borrow the account of a commit with the same author
# name, but only when that name maps to exactly one account in the repo.
#
# citing pydriller:
# @inproceedings{Spadini2018,
#   address = {New York, New York, USA},
#   author = {Spadini, Davide and Aniche, Maur\'{i}cio and Bacchelli, Alberto},
#   booktitle = {Proceedings of the 2018 26th ACM Joint Meeting on European Software Engineering Conference and Symposium on the Foundations of Software Engineering - ESEC/FSE 2018},
#   doi = {10.1145/3236024.3264598},
#   isbn = {9781450355735},
#   keywords = {2018,acm reference format,and alberto bacchelli,davide spadini,git,gitpython,maur\'{i}cio aniche,mining software repositories,pydriller,python},
#   pages = {908--911},
#   publisher = {ACM Press},
#   title = {{PyDriller: Python framework for mining software repositories}},
#   url = {http://dl.acm.org/citation.cfm?doid=3236024.3264598},
#   year = {2018}
# }

import argparse
import os
import datetime as dt

import psycopg2
import requests
from pydriller import Repository
from pydriller.domain.commit import ModificationType

# ---------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------
OWNER = "presmihaylov"
REPO = "todocheck"

# Set both to None for all time.
SINCE = None  # e.g. dt.datetime(2026, 9, 15, tzinfo=dt.timezone.utc)
TO = None

DB = dict(host="localhost", port=5433, dbname="rag_db", user="postgres")  # password via PGPASSWORD

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
API = "https://api.github.com"

STATUS_MAP = {
    ModificationType.ADD: "added",
    ModificationType.DELETE: "removed",
    ModificationType.MODIFY: "modified",
    ModificationType.RENAME: "renamed",
    ModificationType.COPY: "copied",
    ModificationType.UNKNOWN: "changed",
}


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------
def clean(s):
    """Postgres TEXT cannot hold NUL bytes."""
    return s.replace("\x00", "") if isinstance(s, str) else s


def gh_get(path, params=None):
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    r = requests.get(f"{API}{path}", headers=headers, params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def gh_paginate(path, params=None, max_pages=1000):
    params = dict(params or {})
    params["per_page"] = 100
    for page in range(1, max_pages + 1):
        params["page"] = page
        items = gh_get(path, params)
        if not items:
            return
        yield from items
        if len(items) < 100:
            return


def upsert_user(cur, u):
    """u is a GitHub API user dict (at minimum id, login)."""
    cur.execute(
        """
        INSERT INTO users (id, login, name, type, company, location, bio,
                           public_repos, followers, avatar_url, html_url, created_at)
        VALUES (%(id)s, %(login)s, %(name)s, %(type)s, %(company)s, %(location)s,
                %(bio)s, %(public_repos)s, %(followers)s, %(avatar_url)s,
                %(html_url)s, %(created_at)s)
        ON CONFLICT (id) DO UPDATE SET
            login        = EXCLUDED.login,
            name         = COALESCE(EXCLUDED.name, users.name),
            type         = EXCLUDED.type,
            company      = COALESCE(EXCLUDED.company, users.company),
            location     = COALESCE(EXCLUDED.location, users.location),
            bio          = COALESCE(EXCLUDED.bio, users.bio),
            public_repos = COALESCE(EXCLUDED.public_repos, users.public_repos),
            followers    = COALESCE(EXCLUDED.followers, users.followers),
            avatar_url   = COALESCE(EXCLUDED.avatar_url, users.avatar_url),
            html_url     = COALESCE(EXCLUDED.html_url, users.html_url),
            created_at   = COALESCE(EXCLUDED.created_at, users.created_at)
        """,
        {
            "id": u["id"],
            "login": u["login"],
            "name": u.get("name"),
            "type": u.get("type") or "User",
            "company": u.get("company"),
            "location": u.get("location"),
            "bio": u.get("bio"),
            "public_repos": u.get("public_repos"),
            "followers": u.get("followers"),
            "avatar_url": u.get("avatar_url"),
            "html_url": u.get("html_url"),
            "created_at": u.get("created_at"),
        },
    )


# ---------------------------------------------------------------------
# Ingestion steps
# ---------------------------------------------------------------------
def ingest_repository(cur):
    repo = gh_get(f"/repos/{OWNER}/{REPO}")

    # Owner: the repo payload has a trimmed user; fetch the full profile.
    owner = gh_get(f"/users/{repo['owner']['login']}")
    upsert_user(cur, owner)

    cur.execute(
        """
        INSERT INTO repositories (id, owner_id, name, full_name, description, language,
                                  topics, fork, archived, stargazers_count, forks_count,
                                  html_url, created_at, pushed_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (id) DO UPDATE SET
            owner_id = EXCLUDED.owner_id, name = EXCLUDED.name,
            full_name = EXCLUDED.full_name, description = EXCLUDED.description,
            language = EXCLUDED.language, topics = EXCLUDED.topics,
            fork = EXCLUDED.fork, archived = EXCLUDED.archived,
            stargazers_count = EXCLUDED.stargazers_count,
            forks_count = EXCLUDED.forks_count, html_url = EXCLUDED.html_url,
            created_at = EXCLUDED.created_at, pushed_at = EXCLUDED.pushed_at
        """,
        (
            repo["id"], owner["id"], repo["name"], repo["full_name"],
            repo.get("description"), repo.get("language"), repo.get("topics") or [],
            repo["fork"], repo["archived"], repo.get("stargazers_count"),
            repo.get("forks_count"), repo.get("html_url"),
            repo.get("created_at"), repo.get("pushed_at"),
        ),
    )
    return repo["id"], repo["html_url"]


def ingest_contributors(cur, repo_id):
    n = 0
    for c in gh_paginate(f"/repos/{OWNER}/{REPO}/contributors"):
        if "id" not in c:  # anonymous contributors have no account
            continue
        upsert_user(cur, c)
        cur.execute(
            """
            INSERT INTO repository_contributors (repository_id, user_id, contributions)
            VALUES (%s, %s, %s)
            ON CONFLICT (repository_id, user_id)
            DO UPDATE SET contributions = EXCLUDED.contributions
            """,
            (repo_id, c["id"], c["contributions"]),
        )
        n += 1
    return n


def fetch_sha_to_author(cur, max_pages=1000):
    """
    Map commit sha -> GitHub user id using the list-commits endpoint
    (100 commits per request, much cheaper than one call per commit).
    'author' is null when the commit email isn't linked to an account.
    """
    params = {}
    if SINCE:
        params["since"] = SINCE.isoformat()
    if TO:
        params["until"] = TO.isoformat()

    mapping = {}
    for c in gh_paginate(f"/repos/{OWNER}/{REPO}/commits", params, max_pages):
        author = c.get("author")
        if author and author.get("id"):
            upsert_user(cur, author)
            mapping[c["sha"]] = author["id"]
    return mapping


def ingest_commits(cur, repo_id, repo_html_url, sha_to_author, limit=None):
    """limit: only store the newest `limit` commits (for a quick test run)."""
    n_commits = 0
    n_file_mods = 0

    repo_iter = Repository(
        f"https://github.com/{OWNER}/{REPO}", since=SINCE, to=TO,
        order="reverse" if limit else None,  # newest first, matching the GitHub API page
    ).traverse_commits()

    for commit in repo_iter:
        if limit and n_commits >= limit:
            break
        cur.execute(
            """
            INSERT INTO commits (repository_id, sha, message, author_id, author_name,
                                 author_email, committed_at, additions, deletions, html_url)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (repository_id, sha) DO UPDATE SET
                message = EXCLUDED.message,
                author_id = COALESCE(EXCLUDED.author_id, commits.author_id),
                author_name = EXCLUDED.author_name,
                author_email = EXCLUDED.author_email,
                committed_at = EXCLUDED.committed_at,
                additions = EXCLUDED.additions,
                deletions = EXCLUDED.deletions,
                html_url = EXCLUDED.html_url
            RETURNING id
            """,
            (
                repo_id, commit.hash, clean(commit.msg),
                sha_to_author.get(commit.hash),
                clean(commit.author.name), clean(commit.author.email),
                commit.committer_date, commit.insertions, commit.deletions,
                f"{repo_html_url}/commit/{commit.hash}",
            ),
        )
        commit_id = cur.fetchone()[0]

        for pos, parent_sha in enumerate(commit.parents):
            cur.execute(
                """
                INSERT INTO commit_parents (commit_id, parent_sha, position)
                VALUES (%s,%s,%s)
                ON CONFLICT (commit_id, parent_sha) DO UPDATE SET position = EXCLUDED.position
                """,
                (commit_id, parent_sha, pos),
            )

        for mf in commit.modified_files:
            path = mf.new_path or mf.old_path  # deleted files have no new_path
            if path is None:
                continue
            cur.execute(
                """
                INSERT INTO files (repository_id, path) VALUES (%s,%s)
                ON CONFLICT (repository_id, path) DO UPDATE SET path = EXCLUDED.path
                RETURNING id
                """,
                (repo_id, clean(path)),
            )
            file_id = cur.fetchone()[0]

            prev = mf.old_path if mf.change_type == ModificationType.RENAME else None
            cur.execute(
                """
                INSERT INTO commit_files (commit_id, file_id, status, additions,
                                          deletions, previous_filename, patch)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (commit_id, file_id) DO UPDATE SET
                    status = EXCLUDED.status, additions = EXCLUDED.additions,
                    deletions = EXCLUDED.deletions,
                    previous_filename = EXCLUDED.previous_filename,
                    patch = EXCLUDED.patch
                """,
                (
                    commit_id, file_id, STATUS_MAP.get(mf.change_type, "changed"),
                    mf.added_lines, mf.deleted_lines, clean(prev), clean(mf.diff),
                ),
            )
            n_file_mods += 1

        n_commits += 1
        if n_commits % 25 == 0:
            print(f"  ...{n_commits} commits")

    return n_commits, n_file_mods


def resolve_identities(cur, repo_id):
    """
    Link commits GitHub couldn't tie to an account (author_id NULL), for example
    because a work email was used, to the account of other commits with the same
    author name. Only names that map to exactly one account in this repo are used,
    so two different people who happen to share a name are never merged.
    Returns the number of commits updated.
    """
    cur.execute(
        """
        UPDATE commits c
        SET author_id = m.author_id
        FROM (
            SELECT author_name, min(author_id) AS author_id
            FROM commits
            WHERE repository_id = %(repo)s
              AND author_id IS NOT NULL AND author_name IS NOT NULL
            GROUP BY author_name
            HAVING count(DISTINCT author_id) = 1
        ) m
        WHERE c.repository_id = %(repo)s
          AND c.author_id IS NULL
          AND c.author_name = m.author_name
        """,
        {"repo": repo_id},
    )
    return cur.rowcount


# ---------------------------------------------------------------------
def parse_args():
    ap = argparse.ArgumentParser(description="Load a GitHub repo into Postgres.")
    ap.add_argument("--repo", help="owner/name, e.g. presmihaylov/todocheck (default: OWNER/REPO at top of file)")
    ap.add_argument("--since", help="only commits after this date, YYYY-MM-DD (default: SINCE at top of file)")
    return ap.parse_args()


def run(repo=None, since=None, limit=None):
    """repo: "owner/name"; since: "YYYY-MM-DD"; limit: only the newest N commits."""
    global OWNER, REPO, SINCE
    if repo:
        OWNER, REPO = repo.split("/", 1)
    if since:
        SINCE = dt.datetime.fromisoformat(since).replace(tzinfo=dt.timezone.utc)

    print(f"Ingesting {OWNER}/{REPO}  since={SINCE}  to={TO}" + (f"  limit={limit}" if limit else ""))
    if not GITHUB_TOKEN:
        print("Warning: no GITHUB_TOKEN set; limited to 60 GitHub API requests/hour.")

    conn = psycopg2.connect(**DB)
    try:
        with conn, conn.cursor() as cur:  # one transaction: all or nothing
            repo_id, repo_url = ingest_repository(cur)
            print(f"Repository id {repo_id} stored")

            n = ingest_contributors(cur, repo_id)
            print(f"{n} contributors stored")

            # With a limit, the newest commits are all on the first API page.
            sha_to_author = fetch_sha_to_author(cur, max_pages=1 if limit else 1000)
            print(f"{len(sha_to_author)} commits linked to GitHub accounts")

            n_commits, n_mods = ingest_commits(cur, repo_id, repo_url, sha_to_author, limit)

            n_resolved = resolve_identities(cur, repo_id)
            print(f"{n_resolved} unlinked commits matched to an account by author name")

            print(f"Done: {n_commits} commits, {n_mods} file-level modifications")
    finally:
        conn.close()


def main():
    args = parse_args()
    run(args.repo, args.since)


if __name__ == "__main__":
    main()