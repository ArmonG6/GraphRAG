"""Expertise scores: who knows each component of a repository, computed from Postgres.

Run from the backend/ folder, after the graph loader (settings from backend/.env: PG_DSN, NEO4J_*):

    python -m ingestion.expertise                   # score every repository and write it to Neo4j
    python -m ingestion.expertise --dry-run         # what would be written; nothing is
    python -m ingestion.expertise --report          # print the scores instead (--top 5 for more people)
    python -m ingestion.expertise --repo owner/name # any of the above for one repository

No LLM calls, so no cost. Each run rebuilds a repository's components, links and scores from
Postgres, so run it again after new data is ingested.

What it writes to Neo4j (the rest of the graph is left as it is):
    (:Component {component_key, name, repo, is_test})-[:IN]->(:Repository)
    (:File)-[:BELONGS_TO]->(:Component)
    (:Author:Contributor {contributor_id: "email:...", name})-[:AUTHORED]->(:Commit)
        authors with no GitHub account; User nodes get the Contributor label too
    (:Contributor)-[:CONTRIBUTED_TO {score, commit_count, lines_changed, review_count, last_active}]->(:Component)
        everyone with any activity in the component, bots included (is_bot on the person)
    (:Contributor)-[:EXPERT_IN {score, commit_count, lines_changed, review_count, last_active}]->(:Component)
        the component's experts only
    Contributor nodes also get commit_count, pr_count, review_count, first_active and last_active,
    counted over the whole database (pull requests aren't in Neo4j yet).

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
contributors, just not experts. Bots are counted as contributors but never scored. Merge
commits are skipped, because they repeat changes their parents already brought in.
"""

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.config import load_local_env
from retrieval.components import component_key, component_keys, component_name, is_test_component
from retrieval.models import ContributorRef
from retrieval.people import contributor_for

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

    # Bots are counted, so they show up as contributors, but their work has no weight.
    for w in work:
        t = tally(w.person, w.component, w.at)
        t.commits += 1
        t.lines += w.lines
        if not w.person.is_bot:
            t.weight += kind_weight(w.category) * recency_weight(w.at, newest) * size_weight(w.lines)
    for r in reviews:
        for component in r.components:
            t = tally(r.person, component, r.at)
            t.reviews += 1
            if not r.person.is_bot:
                t.weight += REVIEW_WEIGHT * recency_weight(r.at, newest)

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

# A commit with a second parent is a merge commit. Its changes are its parents' work, already
# counted, and a "merge main into my branch" commit would bring in everything merged meanwhile.
NOT_A_MERGE = "NOT EXISTS (SELECT 1 FROM commit_parents mp WHERE mp.commit_id = c.id AND mp.position > 0)"

# One row per file a commit changed. The column names are the ones contributor_for() reads.
COMMIT_FILES = f"""
    SELECT c.id AS commit_id, c.committed_at, c.llm_data, c.author_name, c.author_email,
           u.id AS user_id, u.login, u.name AS user_name, u.type AS user_type,
           f.path, cf.additions, cf.deletions
    FROM commits c
    JOIN commit_files cf ON cf.commit_id = c.id
    JOIN files f ON f.id = cf.file_id
    LEFT JOIN users u ON u.id = c.author_id
    WHERE c.repository_id = %(repo)s AND {NOT_A_MERGE}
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

# The files each pull request changed, through its commits that are in the database: the commit it
# was squash-merged as (merge_commit_sha), and the commits from its branch. Merge commits are left
# out, as everywhere: for a PR merged with a merge commit, its branch commits carry its changes.
PR_FILES = f"""
    SELECT p.id AS pull_request_id, f.path
    FROM pull_requests p
    JOIN commits c ON c.repository_id = p.repository_id AND c.sha = p.merge_commit_sha
    JOIN commit_files cf ON cf.commit_id = c.id
    JOIN files f ON f.id = cf.file_id
    WHERE p.repository_id = %(repo)s AND {NOT_A_MERGE}
    UNION
    SELECT p.id, f.path
    FROM pull_requests p
    JOIN pull_request_commits pc ON pc.pull_request_id = p.id
    JOIN commits c ON c.repository_id = p.repository_id AND c.sha = pc.sha
    JOIN commit_files cf ON cf.commit_id = c.id
    JOIN files f ON f.id = cf.file_id
    WHERE p.repository_id = %(repo)s AND {NOT_A_MERGE}
"""


FILES = "SELECT id, path FROM files WHERE repository_id = %(repo)s"

# Commits with no GitHub account: their authors become Author nodes.
UNLINKED_COMMITS = """
    SELECT id, author_name, author_email FROM commits
    WHERE repository_id = %(repo)s AND author_id IS NULL
"""


# Per person, over the whole database: what a profile shows as "N commits, N PRs, N reviews".
# Pull requests aren't in Neo4j yet, so these totals are stored on each person's node.
PERSON_COMMITS = f"""
    SELECT c.author_id AS user_id, c.author_name, c.author_email, c.committed_at AS at,
           u.login, u.name AS user_name, u.type AS user_type
    FROM commits c LEFT JOIN users u ON u.id = c.author_id
    WHERE {NOT_A_MERGE}
"""

PERSON_PULL_REQUESTS = """
    SELECT p.author_id AS user_id, u.login, u.name AS user_name, u.type AS user_type, p.created_at AS at
    FROM pull_requests p JOIN users u ON u.id = p.author_id
"""

# Once per reviewer and pull request, as in the scores; replies on your own pull request don't count.
PERSON_REVIEWS = """
    SELECT r.reviewer_id AS user_id, u.login, u.name AS user_name, u.type AS user_type,
           max(COALESCE(r.submitted_at, p.created_at)) AS at
    FROM pull_request_reviews r
    JOIN pull_requests p ON p.id = r.pull_request_id
    JOIN users u ON u.id = r.reviewer_id
    WHERE r.reviewer_id IS DISTINCT FROM p.author_id
    GROUP BY r.reviewer_id, u.login, u.name, u.type, r.pull_request_id
"""


@dataclass
class PersonTotals:
    person: ContributorRef
    commits: int = 0
    pull_requests: int = 0
    reviews: int = 0
    first_active: datetime | None = None
    last_active: datetime | None = None


def person_totals(commits: Iterable[dict], pull_requests: Iterable[dict], reviews: Iterable[dict]) -> list[PersonTotals]:
    """Add up each person's commits, pull requests opened and reviews (rows from the PERSON_* queries)."""
    totals: dict[str, PersonTotals] = {}
    for rows, counter in ((commits, "commits"), (pull_requests, "pull_requests"), (reviews, "reviews")):
        for row in rows:
            person = contributor_for(row)
            t = totals.setdefault(person.contributor_id, PersonTotals(person))
            setattr(t, counter, getattr(t, counter) + 1)
            at = row["at"]
            t.first_active = at if t.first_active is None else min(t.first_active, at)
            t.last_active = at if t.last_active is None else max(t.last_active, at)
    return sorted(totals.values(), key=lambda t: t.person.contributor_id)


def load_person_totals(conn) -> list[PersonTotals]:
    have_prs = conn.execute(HAS_REVIEWS).fetchone()["present"]
    return person_totals(conn.execute(PERSON_COMMITS).fetchall(),
                         conn.execute(PERSON_PULL_REQUESTS).fetchall() if have_prs else [],
                         conn.execute(PERSON_REVIEWS).fetchall() if have_prs else [])


@dataclass
class RepoData:
    repo: str
    newest: datetime | None
    commits: int
    work: list[CommitWork]
    reviews: list[Review]
    reviews_skipped: int
    repo_id: int = 0
    files: list[tuple[int, str]] = field(default_factory=list)                   # (file id, path)
    unlinked: list[tuple[int, ContributorRef]] = field(default_factory=list)     # (commit id, author)


def load(conn, repo_id: int, repo: str) -> RepoData:
    """Everything the scores and the graph need for one repository. `conn` has dict rows."""
    params = {"repo": repo_id}
    head = conn.execute(NEWEST_COMMIT, params).fetchone()
    work = commit_work(conn.execute(COMMIT_FILES, params).fetchall(), repo)
    reviews, skipped = [], 0
    if conn.execute(HAS_REVIEWS).fetchone()["present"]:  # databases from before PR ingestion have none
        pr_paths: dict[int, list[str]] = defaultdict(list)
        for row in conn.execute(PR_FILES, params).fetchall():
            pr_paths[row["pull_request_id"]].append(row["path"])
        reviews, skipped = pr_reviews(conn.execute(REVIEWS, params).fetchall(), pr_paths, repo)
    files = [(row["id"], row["path"]) for row in conn.execute(FILES, params).fetchall()]
    unlinked = [(row["id"], contributor_for(row)) for row in conn.execute(UNLINKED_COMMITS, params).fetchall()]
    return RepoData(repo, head["newest"], head["commits"], work, reviews, skipped, repo_id, files, unlinked)


# --- Neo4j ----------------------------------------------------------------------------

@dataclass
class GraphRows:
    """What write_repo() writes for one repository, as plain rows for UNWIND."""

    components: list[dict]
    files: list[dict]
    users: list[dict]
    authors: list[dict]
    authored: list[dict]
    contributed: list[dict]
    experts: list[dict]


def as_utc(at: datetime | None) -> datetime | None:
    """The same moment with a fixed UTC offset. Postgres hands back dates in its own time zone, a
    named one (ZoneInfo) unless that is UTC, and the Neo4j driver crashes Python converting those."""
    return at.astimezone(timezone.utc) if at else at


def graph_rows(data: RepoData, results: list[Expertise]) -> GraphRows:
    names = {component_name(path) for _, path in data.files} | {e.component.split(":", 1)[1] for e in results}
    components = [{"key": component_key(data.repo, name), "name": name, "repo": data.repo,
                   "is_test": is_test_component(name)} for name in sorted(names)]
    files = [{"file_id": file_id, "key": component_key(data.repo, component_name(path))} for file_id, path in data.files]

    people = {e.person.contributor_id: e.person for e in results}
    people.update({person.contributor_id: person for _, person in data.unlinked})
    users, authors = [], []
    for contributor_id, person in sorted(people.items()):
        if contributor_id.startswith("github:"):
            users.append({"user_id": int(contributor_id.split(":", 1)[1]), "contributor_id": contributor_id,
                          "login": person.github_login, "name": person.display_name, "is_bot": person.is_bot})
        else:
            authors.append({"contributor_id": contributor_id, "name": person.display_name, "is_bot": person.is_bot})
    authored = [{"contributor_id": person.contributor_id, "commit_id": commit_id} for commit_id, person in data.unlinked]

    def link(e: Expertise) -> dict:
        return {"contributor_id": e.person.contributor_id, "key": e.component, "score": round(e.score, 4),
                "commit_count": e.commits, "lines_changed": e.lines, "review_count": e.reviews,
                "last_active": as_utc(e.last_active)}

    # Everyone's share goes on CONTRIBUTED_TO too, so a profile can list a non-expert's components.
    contributed = [link(e) for e in results]
    experts = [link(e) for e in results if e.is_expert]
    return GraphRows(components, files, users, authors, authored, contributed, experts)


NEO4J_SCHEMA = [
    "CREATE CONSTRAINT component_key IF NOT EXISTS FOR (c:Component) REQUIRE c.component_key IS UNIQUE",
    "CREATE CONSTRAINT author_contributor_id IF NOT EXISTS FOR (a:Author) REQUIRE a.contributor_id IS UNIQUE",
    "CREATE INDEX contributor_id IF NOT EXISTS FOR (p:Contributor) ON (p.contributor_id)",
]

REPO_IN_GRAPH = "MATCH (r:Repository {pg_id: $repo_id}) RETURN count(r) AS n"

# In order, inside one transaction: (what it does, the GraphRows list it takes, the counter to report, Cypher).
# Old components go first (DETACH DELETE takes their BELONGS_TO, CONTRIBUTED_TO and EXPERT_IN links
# with them), then everything is created again from the current data.
WRITES = [
    ("old components removed", None, "nodes_deleted",
     "MATCH (c:Component {repo: $repo}) DETACH DELETE c"),
    ("old author links removed", None, "relationships_deleted",
     "MATCH (:Author)-[r:AUTHORED]->(:Commit)-[:IN]->(:Repository {pg_id: $repo_id}) DELETE r"),
    ("components", "components", "nodes_created", """
        MATCH (r:Repository {pg_id: $repo_id})
        UNWIND $components AS row
        CREATE (c:Component {component_key: row.key, name: row.name, repo: row.repo, is_test: row.is_test})
        CREATE (c)-[:IN]->(r)"""),
    ("file links", "files", "relationships_created", """
        UNWIND $files AS row
        MATCH (f:File {pg_id: row.file_id}), (c:Component {component_key: row.key})
        CREATE (f)-[:BELONGS_TO]->(c)"""),
    ("users added", "users", "nodes_created", """
        UNWIND $users AS row
        MERGE (u:User {pg_id: row.user_id})
          ON CREATE SET u.login = row.login, u.name = row.name
        SET u:Contributor, u.contributor_id = row.contributor_id, u.is_bot = row.is_bot"""),
    ("authors added", "authors", "nodes_created", """
        UNWIND $authors AS row
        MERGE (a:Author {contributor_id: row.contributor_id})
        SET a:Contributor, a.name = row.name, a.is_bot = row.is_bot"""),
    ("author links", "authored", "relationships_created", """
        UNWIND $authored AS row
        MATCH (a:Author {contributor_id: row.contributor_id}), (c:Commit {pg_id: row.commit_id})
        CREATE (a)-[:AUTHORED]->(c)"""),
    ("CONTRIBUTED_TO", "contributed", "relationships_created", """
        UNWIND $contributed AS row
        MATCH (p:Contributor {contributor_id: row.contributor_id}), (c:Component {component_key: row.key})
        CREATE (p)-[:CONTRIBUTED_TO {score: row.score, commit_count: row.commit_count, lines_changed: row.lines_changed,
                                     review_count: row.review_count, last_active: row.last_active}]->(c)"""),
    ("EXPERT_IN", "experts", "relationships_created", """
        UNWIND $experts AS row
        MATCH (p:Contributor {contributor_id: row.contributor_id}), (c:Component {component_key: row.key})
        CREATE (p)-[:EXPERT_IN {score: row.score, commit_count: row.commit_count, lines_changed: row.lines_changed,
                                review_count: row.review_count, last_active: row.last_active}]->(c)"""),
    ("unused authors removed", None, "nodes_deleted",
     "MATCH (a:Author) WHERE NOT EXISTS { (a)--() } DELETE a"),
]


def write_repo(tx, data: RepoData, rows: GraphRows) -> dict[str, int]:
    """Replace one repository's components, links and scores. `tx` is one Neo4j write transaction."""
    if tx.run(REPO_IN_GRAPH, {"repo_id": data.repo_id}).single()["n"] == 0:
        raise LookupError(f"{data.repo} isn't in Neo4j yet; run the graph loader (sync_github_graph.py) first.")
    done = {}
    for name, rows_name, counter, query in WRITES:
        params = {"repo": data.repo, "repo_id": data.repo_id}
        if rows_name:
            params[rows_name] = getattr(rows, rows_name)
        done[name] = getattr(tx.run(query, params).consume().counters, counter)
    return done


def person_rows(totals: Iterable[PersonTotals]) -> dict[str, list[dict]]:
    """Rows for write_people(): people with a GitHub account, and git authors without one."""
    users, authors = [], []
    for t in totals:
        row = {"contributor_id": t.person.contributor_id, "name": t.person.display_name, "is_bot": t.person.is_bot,
               "commit_count": t.commits, "pr_count": t.pull_requests, "review_count": t.reviews,
               "first_active": as_utc(t.first_active), "last_active": as_utc(t.last_active)}
        if t.person.contributor_id.startswith("github:"):
            users.append(row | {"user_id": int(t.person.contributor_id.split(":", 1)[1]), "login": t.person.github_login})
        else:
            authors.append(row)
    return {"users": users, "authors": authors}


# After every repository is written. Users are merged, so someone who only reviewed or opened pull
# requests still gets a profile; Author nodes exist only through their commits, so they are matched.
PEOPLE_WRITES = [
    ("users", """
        UNWIND $users AS row
        MERGE (u:User {pg_id: row.user_id})
          ON CREATE SET u.login = row.login, u.name = row.name
        SET u:Contributor, u.contributor_id = row.contributor_id, u.is_bot = row.is_bot,
            u.commit_count = row.commit_count, u.pr_count = row.pr_count, u.review_count = row.review_count,
            u.first_active = row.first_active, u.last_active = row.last_active"""),
    ("authors", """
        UNWIND $authors AS row
        MATCH (a:Author {contributor_id: row.contributor_id})
        SET a.commit_count = row.commit_count, a.pr_count = row.pr_count, a.review_count = row.review_count,
            a.first_active = row.first_active, a.last_active = row.last_active"""),
]


def write_people(tx, rows: dict[str, list[dict]]) -> None:
    """Store each person's totals on their node. `tx` is one Neo4j write transaction."""
    for rows_name, query in PEOPLE_WRITES:
        tx.run(query, {rows_name: rows[rows_name]}).consume()


def write_all(driver, scored: list[tuple["RepoData", list[Expertise]]], people: dict[str, list[dict]],
              out: Callable[[str], None] = print,
              err: Callable[[str], None] = lambda line: print(line, file=sys.stderr)) -> list[str]:
    """Write every repository, then everyone's totals. Returns the repositories that aren't in
    Neo4j yet; every other repository, and the totals, are written anyway."""
    failed = []
    for data, results in scored:
        rows = graph_rows(data, results)
        with driver.session() as session:
            try:
                done = session.execute_write(write_repo, data, rows)
            except LookupError as e:
                err(str(e))
                failed.append(data.repo)
                continue
        out(f"{data.repo}: wrote {describe_write(rows, done)}")
    with driver.session() as session:
        session.execute_write(write_people, people)
    out(f"Totals (commits, pull requests, reviews) for "
        f"{plural(len(people['users']) + len(people['authors']), 'person', 'people')}")
    return failed


def describe_rows(rows: GraphRows) -> str:
    return (f"{plural(len(rows.components), 'component')}, {len(rows.files)} file links, "
            f"{plural(len(rows.users) + len(rows.authors), 'person', 'people')} "
            f"({len(rows.authors)} without a GitHub account, on {plural(len(rows.authored), 'commit')}), "
            f"{len(rows.contributed)} CONTRIBUTED_TO and {len(rows.experts)} EXPERT_IN links")


def describe_write(rows: GraphRows, done: dict[str, int]) -> str:
    gaps = [(len(rows.files) - done["file links"], "file"), (len(rows.authored) - done["author links"], "commit")]
    missing = [plural(n, what) for n, what in gaps if n]
    return (f"{plural(done['components'], 'component')} (replacing {done['old components removed']}), "
            f"{done['file links']} of {len(rows.files)} files linked, "
            f"{plural(len(rows.authors), 'author')} without a GitHub account linked to "
            f"{plural(done['author links'], 'commit')}, {done['CONTRIBUTED_TO']} CONTRIBUTED_TO and "
            f"{done['EXPERT_IN']} EXPERT_IN links"
            + (f". Not in Neo4j yet, so not linked: {', '.join(missing)}; run the graph loader again"
               if missing else ""))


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
    parser = argparse.ArgumentParser(description="Score who knows each component of a repository and write it to Neo4j.")
    parser.add_argument("--report", action="store_true", help="print the scores instead of writing them")
    parser.add_argument("--dry-run", action="store_true", help="show what would be written to Neo4j; write nothing")
    parser.add_argument("--repo", help="owner/name (default: every repository in the database)")
    parser.add_argument("--top", type=int, default=3, help="with --report: experts to show per component (default 3)")
    args = parser.parse_args(argv)

    load_local_env()
    needed = ["PG_DSN"] + ([] if args.report or args.dry_run else ["NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"])
    missing = [name for name in needed if not os.environ.get(name)]
    if missing:
        print(f"Missing settings: {', '.join(missing)}. Add them to backend/.env.", file=sys.stderr)
        return 2

    import psycopg  # imported here so the rest of the module (and its tests) need no database driver
    from psycopg.rows import dict_row

    scored: list[tuple[RepoData, list[Expertise]]] = []
    with psycopg.connect(os.environ["PG_DSN"], row_factory=dict_row) as conn:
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
            scored.append((data, score(data.work, data.reviews, data.newest)))
        people = person_rows(load_person_totals(conn)) if not args.report else {}

    if args.report:
        for data, results in scored:
            report(data, results, args.top)
        return 0
    if args.dry_run:
        for data, results in scored:
            print(f"{data.repo}: would write {describe_rows(graph_rows(data, results))}")
        print(f"and totals (commits, pull requests, reviews) for {plural(len(people['users']) + len(people['authors']), 'person', 'people')}")
        return 0

    from neo4j import GraphDatabase

    with GraphDatabase.driver(os.environ["NEO4J_URI"],
                              auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"])) as driver:
        for statement in NEO4J_SCHEMA:
            driver.execute_query(statement)
        failed = write_all(driver, scored, people)
    if failed:
        print(f"Not written: {', '.join(failed)}. Run the graph loader, then this again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
