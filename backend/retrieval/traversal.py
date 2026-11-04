"""Graph traversals for structural questions (who works on what).

By default these functions answer from `retrieval.stub_data` (the fake acme/shop repo).
With RETRIEVAL_BACKEND=neo4j, they read the expertise scores and people in the team's graph
instead (retrieval/neo4j_traversal.py, written by ingestion/expertise.py). Signatures and
return models are final.
Docstrings are written for the LLM that chooses between tools.
"""

from retrieval import neo4j_traversal, stub_data
from retrieval.backend import use_neo4j
from retrieval.models import ContributorProfile, ContributorRef, ContributorRow, ExpertRow

RECENT_COMMITS_IN_PROFILE = neo4j_traversal.RECENT_COMMITS_IN_PROFILE  # the same for both backends


def resolve_component_key(component: str, repo: str | None = None) -> str | None:
    """Turn a component name ("cache") or full key ("owner/repo:cache") into a component_key.

    Returns None if no component matches. On Neo4j, names are matched the way people say them
    ("the issue tracker subsystem" finds "issuetracker"; see retrieval.components.match_component).
    """
    if use_neo4j():
        return neo4j_traversal.resolve_component_key(component, repo)
    wanted = component.strip().strip("/").lower()
    for key, name in stub_data.COMPONENTS.items():
        if repo and not key.startswith(f"{repo}:"):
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


def get_component_contributors(component: str) -> list[ContributorRow]:
    """List everyone who has committed to or reviewed code in a component, unranked by expertise.

    Use for "how many people work on X?", "is X understood by only one person?",
    "who has ever touched X?". Includes bots (flagged with is_bot) so you can
    ignore them. To find the best person for X, use get_experts_for_component.

    Args:
        component: Component name ("cache") or full key ("owner/repo:cache").

    Returns:
        ContributorRows sorted by activity (commits + reviews, most first);
        empty if the component is unknown.

    On Neo4j: the (Contributor)-[:CONTRIBUTED_TO]->(Component) links that ingestion/expertise.py
    writes from commits and reviews of other people's pull requests.
    """
    if use_neo4j():
        return neo4j_traversal.get_component_contributors(component)
    key = resolve_component_key(component)
    if key is None:
        return []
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


def get_contributor_activity(name: str) -> ContributorProfile | None:
    """Summarize what one person works on: their top components, recent commits, PRs and reviews.

    Use for "what does X work on?", "what is X an expert in?", "what has X done
    recently?". Matches display name or GitHub login, case-insensitive. If the
    name is ambiguous, the best match is returned and the rest are listed in
    `other_matches` -- mention the ambiguity in the answer.

    Args:
        name: Person's name or GitHub login (a leading "@" is ignored).

    Returns:
        The ContributorProfile, or None if nobody matches.

    On Neo4j the name is also matched against the git author names on a person's commits,
    so "Preslav" finds the account named "Pres Mihaylov" (those names are in other_names).
    top_components are the components they are the expert on; other_components the others
    they worked on. Both come most active first, with the repository root and test folders last.
    """
    if use_neo4j():
        return neo4j_traversal.get_contributor_activity(name)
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

    return ContributorProfile(
        contributor=person,
        first_active=min(activity_dates, default=None),
        last_active=max(activity_dates, default=None),
        commit_count=len(commits),
        pr_count=len(prs),
        review_count=len(reviews),
        top_components=top_components,
        other_components=other_components,
        recent_commits=commits[:RECENT_COMMITS_IN_PROFILE],
        other_matches=[p for _, p in ranked[1:]],
    ).model_copy(deep=True)
