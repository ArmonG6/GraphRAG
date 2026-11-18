"""Graph traversals for structural questions (who works on what).

By default these functions answer from `retrieval.stub_data` (the fake acme/shop repo).
With RETRIEVAL_BACKEND=neo4j, they read the expertise scores and people in the team's graph
instead (retrieval/neo4j_traversal.py, written by ingestion/expertise.py). Signatures and
return models are final.
Docstrings are written for the LLM that chooses between tools.
"""

from datetime import date, datetime

from retrieval import neo4j_traversal, scope as source_scope, stub_data
from retrieval.backend import use_neo4j
from retrieval.models import ContributorProfile, ContributorRef, ContributorRow, ExpertRow
from retrieval.period import within

RECENT_COMMITS_IN_PROFILE = neo4j_traversal.RECENT_COMMITS_IN_PROFILE  # the same for both backends


def resolve_component_key(component: str, repo: str | None = None,
                          repos: list[str] | None = None) -> str | None:
    """Turn a component name ("cache") or full key ("owner/repo:cache") into a component_key.

    Returns None if no component matches. On Neo4j, names are matched the way people say them
    ("the issue tracker subsystem" finds "issuetracker"; see retrieval.components.match_component).
    `repos` limits the names to those repositories.
    """
    if use_neo4j():
        return neo4j_traversal.resolve_component_key(component, repo, repos=repos)
    selected = source_scope.allowed(repo, repos)
    wanted = component.strip().strip("/").lower()
    for key, name in stub_data.COMPONENTS.items():
        if selected and key.split(":", 1)[0] not in selected:
            continue
        if wanted in (key.lower(), name.lower()):
            return key
    return None


def get_experts_for_component(component: str, limit: int = 5) -> list[ExpertRow]:
    """Rank the people who know a component best, using precomputed expertise scores.

    Use for "who knows X best?", "who should review changes to X?", "who is the
    expert on X?" where X is a component (top-level folder such as "cache" or
    "api"). Scores combine commits, lines changed and code reviews, so people who
    mostly review a component can rank too. Bots are excluded.
    For a topic that is not a component name (e.g. "retry logic"), search by
    topic first. For "how many people work on X?" use get_component_contributors.

    Args:
        component: Component name ("cache") or full key ("owner/repo:cache").
        limit: Maximum experts to return, best first.

    Returns:
        ExpertRows sorted by score (highest first); empty if the component is unknown.

    On Neo4j: MATCH (p:Contributor)-[e:EXPERT_IN]->(:Component {component_key: $key})
    WHERE NOT p.is_bot ... ORDER BY e.score DESC LIMIT $limit. The score is the person's share
    of the component's work (0 to 1); experts have at least 2 commits and 10% of it.
    """
    if use_neo4j():
        return neo4j_traversal.get_experts_for_component(component, limit)
    key = resolve_component_key(component)
    if key is None:
        return []
    rows = [r for r in stub_data.EXPERT_ROWS if r.component_key == key and not r.contributor.is_bot]
    rows.sort(key=lambda r: r.score, reverse=True)
    return [r.model_copy(deep=True) for r in rows[: max(1, limit)]]


def get_component_contributors(component: str, since: date | None = None,
                               until: date | None = None) -> list[ContributorRow]:
    """List everyone who has committed to or reviewed code in a component, unranked by expertise.

    Use for "how many people work on X?", "is X understood by only one person?",
    "who has ever touched X?", "who changed X last year?". Includes bots (flagged
    with is_bot) so you can ignore them. To find the best person for X, use
    get_experts_for_component.

    Args:
        component: Component name ("cache") or full key ("owner/repo:cache").
        since: Only count activity from this date on (YYYY-MM-DD), for a time limit.
        until: Only count activity before this date (YYYY-MM-DD); the date itself is not included.

    Returns:
        ContributorRows sorted by activity (commits + reviews, most first);
        empty if the component is unknown. With a time limit, the counts and
        last active date cover only that period, and people with none are left out.

    On Neo4j: the (Contributor)-[:CONTRIBUTED_TO]->(Component) links that ingestion/expertise.py
    writes from commits and reviews of other people's pull requests. With a time limit, the same
    counts made from the commits and reviews in that period (neo4j_traversal.ACTIVITY_IN_PERIOD).
    """
    if use_neo4j():
        return neo4j_traversal.get_component_contributors(component, since=since, until=until)
    key = resolve_component_key(component)
    if key is None:
        return []
    if since is not None or until is not None:
        return _activity_in_period(since, until, key=key)
    rows = [r for r in stub_data.CONTRIBUTOR_ROWS if r.component_key == key]
    rows.sort(key=lambda r: (r.commit_count + r.review_count, r.lines_changed), reverse=True)
    return [r.model_copy(deep=True) for r in rows]


def _match_rank(person: ContributorRef, query: str) -> int | None:
    """0 = exact name/login/id, 1 = whole word of the name, 2 = substring, None = no match."""
    name, login = person.display_name.lower(), (person.github_login or "").lower()
    if query in (name, login, person.contributor_id.lower()):
        return 0
    if query in name.split():
        return 1
    if query in name or query in login:
        return 2
    return None


def get_contributor_activity(name: str, since: date | None = None,
                             until: date | None = None) -> ContributorProfile | None:
    """Summarize what one person works on: their top components, recent commits, PRs and reviews.

    Use for "what does X work on?", "what is X an expert in?", "what has X done
    recently?", "what has X done since March?". Matches display name or GitHub login,
    case-insensitive. If the name is ambiguous, the best match is returned and the rest
    are listed in `other_matches` -- mention the ambiguity in the answer.

    Args:
        name: Person's name or GitHub login (a leading "@" is ignored).
        since: Only count activity from this date on (YYYY-MM-DD), for a time limit.
        until: Only count activity before this date (YYYY-MM-DD); the date itself is not included.

    Returns:
        The ContributorProfile, or None if nobody matches. With a time limit, the
        commit, pull request and review counts, the recent commits and
        period_components cover only that period; expertise and the first and last
        active dates still cover all history.

    On Neo4j the name is also matched against the git author names on a person's commits,
    so "Preslav" finds the account named "Pres Mihaylov" (those names are in other_names).
    top_components are the components they are the expert on; other_components the others
    they worked on. Both come most active first, with the repository root and test folders last.
    """
    if use_neo4j():
        return neo4j_traversal.get_contributor_activity(name, since=since, until=until)
    query = name.strip().lstrip("@").lower()
    if not query:
        return None

    ranked = sorted(
        ((rank, person) for person in stub_data.CONTRIBUTORS.values()
         if (rank := _match_rank(person, query)) is not None),
        key=lambda pair: pair[0],
    )
    if not ranked:
        return None
    person = ranked[0][1]
    pid = person.contributor_id

    commits = sorted((c for c in stub_data.COMMITS if c.author.contributor_id == pid),
                     key=lambda c: c.committed_at, reverse=True)
    prs = [pr for pr in stub_data.PULL_REQUESTS if pr.author.contributor_id == pid]
    reviews = [r for pr in stub_data.PULL_REQUESTS for r in pr.reviewers if r.contributor_id == pid]
    activity_dates = ([c.committed_at for c in commits] + [pr.created_at for pr in prs]
                      + [r.submitted_at for r in reviews if r.submitted_at])
    top_components = sorted((r for r in stub_data.EXPERT_ROWS if r.contributor.contributor_id == pid),
                            key=lambda r: r.score, reverse=True)
    expert_keys = {r.component_key for r in top_components}
    other_components = sorted((r for r in stub_data.CONTRIBUTOR_ROWS
                               if r.contributor.contributor_id == pid and r.component_key not in expert_keys),
                              key=lambda r: (r.commit_count + r.review_count, r.lines_changed), reverse=True)

    first_active, last_active = min(activity_dates, default=None), max(activity_dates, default=None)
    in_period = None
    if since is not None or until is not None:
        commits = [c for c in commits if within(c.committed_at, since, until)]
        prs = [pr for pr in prs if within(pr.created_at, since, until)]
        reviews = [at for (reviewer, _), at in _reviews().items() if reviewer == pid and within(at, since, until)]
        in_period = _activity_in_period(since, until, contributor_id=pid)[:neo4j_traversal.TOP_COMPONENTS_IN_PROFILE]

    return ContributorProfile(
        contributor=person,
        first_active=first_active,
        last_active=last_active,
        commit_count=len(commits),
        pr_count=len(prs),
        review_count=len(reviews),
        top_components=top_components,
        other_components=other_components,
        period_components=in_period,
        recent_commits=commits[:RECENT_COMMITS_IN_PROFILE],
        other_matches=[p for _, p in ranked[1:]],
    ).model_copy(deep=True)


# --- Activity inside a time limit (made-up data) --------------------------------------------

def _reviews() -> dict[tuple[str, str], datetime]:
    """(reviewer, pr_key) -> when they last reviewed it: once per pull request, never their own."""
    latest: dict[tuple[str, str], datetime] = {}
    for pr in stub_data.PULL_REQUESTS:
        for review in pr.reviewers:
            if review.contributor_id == pr.author.contributor_id:
                continue  # replies on their own pull request
            at = review.submitted_at or pr.created_at
            key = (review.contributor_id, pr.pr_key)
            latest[key] = max(latest.get(key, at), at)
    return latest


def _activity_in_period(since: date | None, until: date | None, *, key: str | None = None,
                        contributor_id: str | None = None) -> list[ContributorRow]:
    """Commits and reviews per person and component inside the period, counted as on Neo4j."""
    people = {**stub_data.CONTRIBUTORS}
    counts: dict[tuple[str, str], dict] = {}

    def add(pid: str, component_key: str, at: datetime, commits=0, lines=0, reviews=0) -> None:
        if (key and component_key != key) or (contributor_id and pid != contributor_id):
            return
        row = counts.setdefault((pid, component_key), {"commits": 0, "lines": 0, "reviews": 0, "last": at})
        row["commits"] += commits
        row["lines"] += lines
        row["reviews"] += reviews
        row["last"] = max(row["last"], at)

    for c in stub_data.COMMITS:
        if within(c.committed_at, since, until):
            people.setdefault(c.author.contributor_id, c.author)
            for component_key in c.component_keys:
                add(c.author.contributor_id, component_key, c.committed_at, commits=1, lines=c.additions + c.deletions)
    pull_requests = {pr.pr_key: pr for pr in stub_data.PULL_REQUESTS}
    for (pid, pr_key), at in _reviews().items():
        if within(at, since, until):
            for component_key in pull_requests[pr_key].component_keys:
                add(pid, component_key, at, reviews=1)

    rows = [ContributorRow(contributor=people[pid], component_key=component_key, commit_count=row["commits"],
                           lines_changed=row["lines"], review_count=row["reviews"], last_active=row["last"])
            for (pid, component_key), row in counts.items()]
    rows.sort(key=lambda r: (-(r.commit_count + r.review_count), -r.lines_changed, r.component_key,
                             r.contributor.contributor_id))
    return [r.model_copy(deep=True) for r in rows]
