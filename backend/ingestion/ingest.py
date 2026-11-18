# pip install -r ../requirements.txt
#
# Populates the rag_db tables defined in schema.sql from a GitHub repo.
#
# PyDriller supplies commits, parents, files and patches from a local clone.
# It has no GitHub ids, so the GitHub REST API supplies the users,
# repository metadata, contributors and commit -> author account links.
# The API also supplies pull requests with their commits, reviews and comments.
#
# Run (from this folder):
#   export PGPASSWORD=postgres       # or rely on ~/.pgpass
#   env -u GITHUB_TOKEN python ingest.py                                  # uses OWNER / REPO below
#   env -u GITHUB_TOKEN python ingest.py --repo owner/name --since 2026-09-01
#   env -u GITHUB_TOKEN python ingest.py --repo owner/name --skip-prs     # commits only
#
# Or let run.py do ingest + enrich in one command: python run.py --repo owner/name
#
# Notes:
#   - Settings (PG_DSN, GITHUB_TOKEN) come from your terminal or from backend/.env;
#     the terminal wins. Without PG_DSN, Postgres is expected on localhost:5433 (see DB
#     below and USAGE.md), with the password in PGPASSWORD.
#   - In a GitHub Codespace the built-in GITHUB_TOKEN is rejected by the API (401),
#     so run with `env -u GITHUB_TOKEN` (60 API requests/hour), or export your own
#     personal access token as GITHUB_TOKEN for 5000 requests/hour.
#   - Pull requests cost about 4 API requests each (reviews, commits, two kinds of
#     comments), so a full run on a repo with many PRs needs your own GITHUB_TOKEN.
#     They are saved one PR at a time: if the rate limit runs out, the PRs done so far
#     are kept, and a re-run picks the rest up.
#   - Set OWNER / REPO / SINCE / TO below. SINCE = None means full history.
#   - Several repositories can live in one database: every row is keyed on the
#     repository, so run.py --repo one --repo two fills both. Reload schema.sql only
#     to start over.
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
from pathlib import Path

import psycopg2
import requests
from dotenv import load_dotenv
from pydriller import Repository
from pydriller.domain.commit import ModificationType

try:                                     # python -m ingestion.ingest
    from . import sources
except ImportError:                      # python ingest.py, from this folder
    import sources

# ---------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------
OWNER = "presmihaylov"
REPO = "todocheck"

# Set both to None for all time.
SINCE = None  # e.g. dt.datetime(2026, 9, 15, tzinfo=dt.timezone.utc)
TO = None

# Used when PG_DSN isn't set: the Docker Postgres from USAGE.md, password via PGPASSWORD.
DB = dict(host="localhost", port=5433, dbname="rag_db", user="postgres")

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"  # backend/.env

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
def load_settings():
    """
    Read backend/.env into the environment. Settings already set in the terminal win.
    Called when the script runs, not on import, so tests never pick up real keys.
    """
    load_dotenv(ENV_FILE, override=False)


def connect(schema="public"):
    """
    Postgres from PG_DSN if it is set, otherwise the Docker Postgres in DB.

    The schema pins the search_path, so an unqualified table name always resolves to
    the intended source: "public" for the GitHub tables, "jira,public" for the Jira
    loader (which also writes the sources registry in public).
    """
    options = f"-c search_path={schema}"
    dsn = os.environ.get("PG_DSN")
    return psycopg2.connect(dsn, options=options) if dsn else psycopg2.connect(options=options, **DB)


def clean(s):
    """Postgres TEXT cannot hold NUL bytes."""
    return s.replace("\x00", "") if isinstance(s, str) else s


def git_path(path, sep=os.sep):
    """
    A file path as git writes it, with "/" between folders. PyDriller converts paths to
    the operating system's separator (checker\\checker.go on Windows), so without this,
    ingests run on Windows and Linux would store the same file under different paths.
    """
    return path.replace(sep, "/") if path else path


class RateLimited(Exception):
    pass


def gh_get(path, params=None):
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = requests.get(f"{API}{path}", headers=headers, params=params, timeout=30)
    if r.status_code in (403, 429) and r.headers.get("X-RateLimit-Remaining") == "0":
        reset = dt.datetime.fromtimestamp(int(r.headers.get("X-RateLimit-Reset", 0)))
        raise RateLimited(
            f"GitHub API rate limit reached; it resets at {reset:%H:%M}. "
            "Set GITHUB_TOKEN to a personal access token for 5000 requests/hour."
        )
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
            path = git_path(mf.new_path or mf.old_path)  # deleted files have no new_path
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

            prev = git_path(mf.old_path) if mf.change_type == ModificationType.RENAME else None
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


def ingest_pull_request(cur, repo_id, pr):
    """Store one PR (a list-endpoint dict) with its commits, reviews and comments."""
    n = pr["number"]
    author = pr.get("user")  # None for deleted ("ghost") accounts
    if author:
        upsert_user(cur, author)
    cur.execute(
        """
        INSERT INTO pull_requests (id, repository_id, number, title, body, state, draft,
                                   author_id, created_at, closed_at, merged_at,
                                   merge_commit_sha, html_url)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (id) DO UPDATE SET
            title = EXCLUDED.title, body = EXCLUDED.body, state = EXCLUDED.state,
            draft = EXCLUDED.draft, author_id = EXCLUDED.author_id,
            closed_at = EXCLUDED.closed_at, merged_at = EXCLUDED.merged_at,
            merge_commit_sha = EXCLUDED.merge_commit_sha, html_url = EXCLUDED.html_url
        """,
        (
            pr["id"], repo_id, n, clean(pr["title"]), clean(pr.get("body")), pr["state"],
            bool(pr.get("draft")), author and author["id"], pr["created_at"],
            pr.get("closed_at"), pr.get("merged_at"), pr.get("merge_commit_sha"),
            pr.get("html_url"),
        ),
    )

    for c in gh_paginate(f"/repos/{OWNER}/{REPO}/pulls/{n}/commits"):
        cur.execute(
            "INSERT INTO pull_request_commits (pull_request_id, sha) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (pr["id"], c["sha"]),
        )

    n_reviews = 0
    for r in gh_paginate(f"/repos/{OWNER}/{REPO}/pulls/{n}/reviews"):
        if r["state"] == "PENDING":  # unsubmitted draft review
            continue
        reviewer = r.get("user")
        if reviewer:
            upsert_user(cur, reviewer)
        cur.execute(
            """
            INSERT INTO pull_request_reviews (id, pull_request_id, reviewer_id, state, body,
                                              commit_sha, submitted_at, html_url)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (id) DO UPDATE SET
                state = EXCLUDED.state, body = EXCLUDED.body,
                submitted_at = EXCLUDED.submitted_at
            """,
            (
                r["id"], pr["id"], reviewer and reviewer["id"], r["state"],
                clean(r.get("body")) or None, r.get("commit_id"), r.get("submitted_at"),
                r.get("html_url"),
            ),
        )
        n_reviews += 1

    n_comments = 0
    sources = [
        ("conversation", f"/repos/{OWNER}/{REPO}/issues/{n}/comments"),
        ("review", f"/repos/{OWNER}/{REPO}/pulls/{n}/comments"),
    ]
    for kind, path in sources:
        for c in gh_paginate(path):
            commenter = c.get("user")
            if commenter:
                upsert_user(cur, commenter)
            cur.execute(
                """
                INSERT INTO pull_request_comments (github_id, kind, pull_request_id, author_id,
                                                   review_id, path, body, created_at, html_url)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (kind, github_id) DO UPDATE SET body = EXCLUDED.body
                """,
                (
                    c["id"], kind, pr["id"], commenter and commenter["id"],
                    c.get("pull_request_review_id"), clean(c.get("path")),
                    clean(c.get("body")) or "", c["created_at"], c.get("html_url"),
                ),
            )
            n_comments += 1

    return n_reviews, n_comments


def ingest_pull_requests(conn, repo_id, limit=None):
    """
    Store PRs newest first, each in its own transaction, so a rate-limit stop
    keeps the PRs already done. SINCE applies to the PR's creation date.
    Returns (prs, reviews, comments) stored.
    """
    params = {"state": "all", "sort": "created", "direction": "desc"}
    n_prs = n_reviews = n_comments = 0
    for pr in gh_paginate(f"/repos/{OWNER}/{REPO}/pulls", params, max_pages=1 if limit else 1000):
        if limit and n_prs >= limit:
            break
        if SINCE and dt.datetime.fromisoformat(pr["created_at"]) < SINCE:
            break  # sorted newest first, so the rest are older too
        with conn, conn.cursor() as cur:
            r, c = ingest_pull_request(cur, repo_id, pr)
        n_prs += 1
        n_reviews += r
        n_comments += c
        if n_prs % 25 == 0:
            print(f"  ...{n_prs} pull requests")
    return n_prs, n_reviews, n_comments


# ---------------------------------------------------------------------
def parse_args():
    ap = argparse.ArgumentParser(description="Load a GitHub repo into Postgres.")
    ap.add_argument("--repo", help="owner/name, e.g. presmihaylov/todocheck (default: OWNER/REPO at top of file)")
    ap.add_argument("--since", help="only commits and PRs after this date, YYYY-MM-DD (default: SINCE at top of file)")
    ap.add_argument("--skip-prs", action="store_true", help="do not ingest pull requests, reviews and comments")
    return ap.parse_args()


def run(repo=None, since=None, limit=None, skip_prs=False):
    """repo: "owner/name"; since: "YYYY-MM-DD"; limit: only the newest N commits and N PRs."""
    global OWNER, REPO, SINCE
    load_settings()
    if repo:
        OWNER, REPO = repo.split("/", 1)
    if since:
        SINCE = dt.datetime.fromisoformat(since).replace(tzinfo=dt.timezone.utc)

    print(f"Ingesting {OWNER}/{REPO}  since={SINCE}  to={TO}" + (f"  limit={limit}" if limit else ""))
    if not os.environ.get("GITHUB_TOKEN"):
        print("Warning: no GITHUB_TOKEN set; limited to 60 GitHub API requests/hour.")

    external_id = sources.github_id(f"{OWNER}/{REPO}")
    conn = connect()
    try:
        if sources.ensure_schema(conn):
            print("Created public.sources (sources.sql)")
        with conn, conn.cursor() as cur:  # one transaction: all or nothing
            source_id = sources.upsert_source(cur, sources.GITHUB, external_id, label=external_id)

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

            print(f"{n_commits} commits, {n_mods} file-level modifications stored")

        if skip_prs:
            print("Skipping pull requests (--skip-prs)")
        else:
            try:
                n_prs, n_reviews, n_comments = ingest_pull_requests(conn, repo_id, limit)
            except RateLimited as e:
                with conn, conn.cursor() as cur:
                    sources.record_sync(cur, source_id, error=str(e))
                raise SystemExit(f"Stopped during pull requests: {e}\n"
                                 "Commits and the PRs done so far are saved; re-run to continue.")
            print(f"{n_prs} pull requests, {n_reviews} reviews, {n_comments} comments stored")
        with conn, conn.cursor() as cur:
            sources.record_sync(cur, source_id)
        print("Done")
    finally:
        conn.close()


def main():
    args = parse_args()
    run(args.repo, args.since, skip_prs=args.skip_prs)


if __name__ == "__main__":
    main()