"""Expertise scores: who knows each component of a repository, computed from Postgres.

Run from the backend/ folder (PG_DSN comes from backend/.env):

    python -m ingestion.expertise --report                     # every repository in the database
    python -m ingestion.expertise --report --repo owner/name
    python -m ingestion.expertise --report --top 5             # more people per component

For now it only prints the scores; nothing is written anywhere. No LLM calls, so no cost.

A component is a top-level folder, or "(root)" for files at the top of the repository (see
retrieval/components.py). For one person and one component:

- each of their commits that changed files in the component adds  kind x recency x size
    kind     the commit's category from its LLM summary (KIND_WEIGHTS)
    recency  halves every 3 years, counted back from the repository's newest commit
    size     1 + log10(1 + lines changed in the component): a 1,000-line change counts about
             4 times a 1-line one, not 1,000 times
- each pull request by someone else that they reviewed, and that changed the component, adds
  REVIEW_WEIGHT x recency, once per pull request however many review rounds it took
- their score is their share of everyone's total for the component, from 0 to 1.

To be listed as a component's expert, a person needs MIN_COMMITS commits there and MIN_SHARE of
its work. Everyone's work counts towards the total, and people below that are still
contributors, just not experts. Bots are left out. Merge commits are skipped, because they repeat
changes their parents already brought in.
"""

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from app.config import load_local_env
from retrieval.components import component_key, component_keys, component_name
from retrieval.models import ContributorRef
from retrieval.neo4j_search import contributor_for

KIND_WEIGHTS = {"feature": 1.0, "bugfix": 1.0, "refactor": 0.8, "test": 0.6, "chore": 0.4, "docs": 0.3}
UNKNOWN_KIND_WEIGHT = 0.5  # a commit whose summary has no category (yet)
# 3 years: recent work breaks ties, but a newcomer's small change doesn't outrank the person who
# built the component. The spike tried 18 months first, which did exactly that on todocheck.
HALF_LIFE_DAYS = 365.25 * 3
REVIEW_WEIGHT = 0.5
MIN_COMMITS = 2
MIN_SHARE = 0.10


@dataclass(frozen=True)
class CommitWork:
    """One commit's changes inside one component."""

    person: ContributorRef
    component: str  # component key, e.g. "presmihaylov/todocheck:checker"
    lines: int      # additions + deletions in this component
    category: str | None
    at: datetime


@dataclass(frozen=True)
class Review:
    """One person's review of someone else's pull request, counted once per pull request."""

    person: ContributorRef
    components: frozenset[str]  # every component the pull request changed
    at: datetime                # their latest review of it


@dataclass
class Expertise:
    """One person's activity and score in one component."""

    person: ContributorRef
    component: str
    weight: float = 0.0
    commits: int = 0
    lines: int = 0
    reviews: int = 0
    last_active: datetime | None = None
    score: float = 0.0  # share of the component's total weight, 0 to 1

    @property
    def is_expert(self) -> bool:
        return self.commits >= MIN_COMMITS and self.score >= MIN_SHARE and not self.person.is_bot


# --- The formula -----------------------------------------------------------------------

def kind_weight(category: str | None) -> float:
    return KIND_WEIGHTS.get((category or "").strip().lower(), UNKNOWN_KIND_WEIGHT)


def recency_weight(at: datetime, newest: datetime) -> float:
    """1 on the newest commit's day, 0.5 three years before it, 0.25 six years before."""
    age_days = max((newest - at).total_seconds() / 86400, 0.0)
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def size_weight(lines: int) -> float:
    return 1.0 + math.log10(1 + max(lines, 0))


def score(work: Iterable[CommitWork], reviews: Iterable[Review], newest: datetime) -> list[Expertise]:
    """Everyone's activity and score in each component: by component, highest score first."""
    tallies: dict[tuple[str, str], Expertise] = {}

    def tally(person: ContributorRef, component: str, at: datetime) -> Expertise:
        t = tallies.setdefault((component, person.contributor_id), Expertise(person, component))
        if t.last_active is None or at > t.last_active:
            t.last_active = at
        return t

    for w in work:
        if w.person.is_bot:
            continue
        t = tally(w.person, w.component, w.at)
        t.weight += kind_weight(w.category) * recency_weight(w.at, newest) * size_weight(w.lines)
        t.commits += 1
        t.lines += w.lines
    for r in reviews:
        if r.person.is_bot:
            continue
        for component in r.components:
            t = tally(r.person, component, r.at)
            t.weight += REVIEW_WEIGHT * recency_weight(r.at, newest)
            t.reviews += 1

    totals: dict[str, float] = defaultdict(float)
    for t in tallies.values():
        totals[t.component] += t.weight
    for t in tallies.values():
        t.score = t.weight / totals[t.component] if totals[t.component] else 0.0
    return sorted(tallies.values(), key=lambda t: (t.component, -t.score, t.person.display_name))


# --- From database rows ----------------------------------------------------------------

def category_of(llm_data: str | None) -> str | None:
    """The 'category' field of commits.llm_data (JSON written by enrich.py), if there is one."""
    try:
        data = json.loads(llm_data) if llm_data else None
    except (TypeError, ValueError):
        return None
    category = data.get("category") if isinstance(data, dict) else None
    return category if isinstance(category, str) else None


def commit_work(rows: Iterable[dict], repo: str) -> list[CommitWork]:
    """One CommitWork per commit and component, from one row per changed file (COMMIT_FILES)."""
    grouped: dict[tuple[int, str], tuple[dict, int]] = {}
    for row in rows:
        key = (row["commit_id"], component_key(repo, component_name(row["path"])))
        first, lines = grouped.get(key, (row, 0))
        grouped[key] = (first, lines + (row["additions"] or 0) + (row["deletions"] or 0))
    return [CommitWork(contributor_for(row), component, lines, category_of(row["llm_data"]), row["committed_at"])
            for (_, component), (row, lines) in grouped.items()]


def pr_reviews(rows: Iterable[dict], pr_paths: dict[int, list[str]], repo: str) -> tuple[list[Review], int]:
    """Reviews with the components their pull request changed (REVIEWS, PR_FILES).

    Also returns how many were skipped because none of the pull request's commits are in the
    database (it was never merged, for example), so there is no way to tell what it changed.
    """
    reviews, skipped = [], 0
    for row in rows:
        paths = pr_paths.get(row["pull_request_id"])
        if not paths:
            skipped += 1
            continue
        reviews.append(Review(contributor_for(row), frozenset(component_keys(repo, paths)), row["at"]))
    return reviews, skipped


# --- Postgres -------------------------------------------------------------------------

REPOSITORIES = "SELECT id, full_name FROM repositories ORDER BY full_name"

NEWEST_COMMIT = "SELECT max(committed_at) AS newest, count(*) AS commits FROM commits WHERE repository_id = %(repo)s"

# One row per file a commit changed. The column names are the ones contributor_for() reads.
COMMIT_FILES = """
    SELECT c.id AS commit_id, c.committed_at, c.llm_data, c.author_name, c.author_email,
           u.id AS user_id, u.login, u.name AS user_name, u.type AS user_type,
           f.path, cf.additions, cf.deletions
    FROM commits c
    JOIN commit_files cf ON cf.commit_id = c.id
    JOIN files f ON f.id = cf.file_id
    LEFT JOIN users u ON u.id = c.author_id
    WHERE c.repository_id = %(repo)s
      AND (SELECT count(*) FROM commit_parents p WHERE p.commit_id = c.id) < 2  -- not a merge commit
"""

HAS_REVIEWS = "SELECT to_regclass('pull_request_reviews') IS NOT NULL AS present"

# One row per reviewer and pull request. Replies on your own pull request are not reviews.
REVIEWS = """
    SELECT r.pull_request_id, max(COALESCE(r.submitted_at, p.created_at)) AS at,
           u.id AS user_id, u.login, u.name AS user_name, u.type AS user_type
    FROM pull_request_reviews r
    JOIN pull_requests p ON p.id = r.pull_request_id
    JOIN users u ON u.id = r.reviewer_id
    WHERE p.repository_id = %(repo)s
      AND r.reviewer_id IS DISTINCT FROM p.author_id
    GROUP BY r.pull_request_id, u.id, u.login, u.name, u.type
"""

# The files each pull request changed, through its commits that are in the database: the
# squash or merge commit (merge_commit_sha), or commits from its branch.
PR_FILES = """
    SELECT DISTINCT p.id AS pull_request_id, f.path
    FROM pull_requests p
    JOIN commits c ON c.repository_id = p.repository_id
     AND (c.sha = p.merge_commit_sha
          OR EXISTS (SELECT 1 FROM pull_request_commits pc WHERE pc.pull_request_id = p.id AND pc.sha = c.sha))
    JOIN commit_files cf ON cf.commit_id = c.id
    JOIN files f ON f.id = cf.file_id
    WHERE p.repository_id = %(repo)s
"""


@dataclass
class RepoData:
    repo: str
    newest: datetime | None
    commits: int
    work: list[CommitWork]
    reviews: list[Review]
    reviews_skipped: int


def load(conn, repo_id: int, repo: str) -> RepoData:
    """Everything the scores need for one repository. `conn` is a psycopg connection with dict rows."""
    params = {"repo": repo_id}
    head = conn.execute(NEWEST_COMMIT, params).fetchone()
    work = commit_work(conn.execute(COMMIT_FILES, params).fetchall(), repo)
    reviews, skipped = [], 0
    if conn.execute(HAS_REVIEWS).fetchone()["present"]:  # databases from before PR ingestion have none
        pr_paths: dict[int, list[str]] = defaultdict(list)
        for row in conn.execute(PR_FILES, params).fetchall():
            pr_paths[row["pull_request_id"]].append(row["path"])
        reviews, skipped = pr_reviews(conn.execute(REVIEWS, params).fetchall(), pr_paths, repo)
    return RepoData(repo, head["newest"], head["commits"], work, reviews, skipped)


# --- The report -----------------------------------------------------------------------

def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def person_label(person: ContributorRef) -> str:
    login = person.github_login
    return f"{person.display_name} ({login})" if login and login != person.display_name else person.display_name


def report(data: RepoData, results: list[Expertise], top: int = 3, out: Callable[[str], None] = print) -> None:
    by_component: dict[str, list[Expertise]] = defaultdict(list)
    for e in results:
        by_component[e.component].append(e)
    commits = Counter(w.component for w in data.work)

    skipped = (f"; {data.reviews_skipped} more skipped, because their pull request's changes aren't in the database"
               if data.reviews_skipped else "")
    out(f"{data.repo}: {len(by_component)} components, {data.commits} commits, "
        f"{len(data.reviews)} reviews of other people's pull requests{skipped}")
    out(f"Newest commit {data.newest:%Y-%m-%d}. Weights: "
        + ", ".join(f"{kind} {w}" for kind, w in KIND_WEIGHTS.items())
        + f"; recency halves every {HALF_LIFE_DAYS / 365.25:g} years; size 1 + log10(1 + lines); "
          f"review {REVIEW_WEIGHT}; experts need {MIN_COMMITS}+ commits and {MIN_SHARE:.0%}+ of the work")

    for component in sorted(by_component, key=lambda c: (-commits[c], c)):
        people = by_component[component]
        experts = [e for e in people if e.is_expert][:top]
        name = component.split(":", 1)[1]
        out(f"\n{name}  ({plural(commits[component], 'commit')}, {plural(len(people), 'person', 'people')})")
        if not experts:
            out(f"   no one with {MIN_COMMITS}+ commits and {MIN_SHARE:.0%}+ of the work here")
        for rank, e in enumerate(experts, 1):
            out(f"   {rank}. {person_label(e.person):<34} {e.score:>4.0%}   {e.commits:>3} commits  "
                f"{e.lines:>6,} lines  {e.reviews:>3} reviews   last active {e.last_active:%Y-%m-%d}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score who knows each component of a repository.")
    parser.add_argument("--report", action="store_true", help="print the scores (the only mode so far; nothing is written)")
    parser.add_argument("--repo", help="owner/name (default: every repository in the database)")
    parser.add_argument("--top", type=int, default=3, help="experts to show per component (default 3)")
    args = parser.parse_args(argv)
    if not args.report:
        parser.error("only --report is available so far; writing the scores to Neo4j comes next")

    load_local_env()
    dsn = os.environ.get("PG_DSN")
    if not dsn:
        print("PG_DSN is not set. Add it to backend/.env.", file=sys.stderr)
        return 2

    import psycopg  # imported here so the rest of the module (and its tests) need no database driver
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        repos = conn.execute(REPOSITORIES).fetchall()
        if args.repo:
            repos = [r for r in repos if r["full_name"].lower() == args.repo.lower()]
            if not repos:
                print(f"No repository {args.repo} in the database.", file=sys.stderr)
                return 2
        for repo in repos:
            data = load(conn, repo["id"], repo["full_name"])
            if not data.work:
                print(f"{repo['full_name']}: no commits with file changes yet")
                continue
            report(data, score(data.work, data.reviews, data.newest), args.top)
    return 0


if __name__ == "__main__":
    sys.exit(main())
