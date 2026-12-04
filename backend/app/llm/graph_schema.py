"""The contribution graph in Neo4j, described for an LLM that writes its own Cypher query.

The graph loader (ingestion/sync_github_graph.py) copies Postgres into Neo4j, and the
expertise job (ingestion/expertise.py) adds the components and scores. Only what a query
needs is listed: internal properties (pg_id, repository_id, author_id, embedding, ...) are
left out on purpose.

tests/test_graph_schema.py checks this against the real graph (with RUN_NEO4J_TESTS=1):
everything listed here must exist, and every label and relationship type in the graph
must be listed. When the loader or the expertise job changes the graph, update this file.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class NodeType:
    label: str
    properties: tuple[str, ...]
    about: str = ""
    # Extra labels some of these nodes also carry, described in `about`.
    sublabels: tuple[str, ...] = ()


@dataclass(frozen=True)
class RelType:
    source: str
    type: str
    target: str
    properties: tuple[str, ...] = ()
    about: str = ""


NODES: tuple[NodeType, ...] = (
    NodeType(
        "Contributor",
        ("contributor_id", "name", "login", "is_bot", "commit_count", "pr_count", "review_count",
         "first_active", "last_active"),
        'A person. Also labelled User when they have a GitHub account (contributor_id "github:<id>", '
        'login set), or Author when they are only a git author (contributor_id "email:<address>", no login). '
        "commit_count, pr_count and review_count are totals over all repositories.",
        sublabels=("User", "Author"),
    ),
    NodeType("Repository", ("full_name", "name", "description", "language"), 'full_name is "owner/name".'),
    NodeType(
        "Commit",
        ("sha", "message", "committed_at", "additions", "deletions", "author_name",
         "llm_summary", "llm_category", "llm_priority", "llm_skills", "llm_task"),
        "llm_summary is a one-sentence summary of the change. "
        "llm_category is feature, bugfix, refactor, docs, test or chore. "
        "llm_priority is critical, high, normal or low. llm_skills is a list of strings.",
    ),
    NodeType(
        "PullRequest",
        ("number", "title", "body", "state", "draft", "created_at", "merged_at", "closed_at",
         "llm_summary", "llm_category", "llm_priority", "llm_skills", "llm_task"),
        "state is open or closed; merged_at is null unless it was merged. "
        "The llm_ properties are as on Commit; for a pull request that was not merged, "
        "llm_summary says what it proposed.",
    ),
    NodeType("File", ("path",), 'path is relative to the repository root, with "/" between folders.'),
    NodeType(
        "Component",
        ("component_key", "name", "repo", "is_test"),
        'A top-level folder, or "(root)" for the files at the top of the repository. '
        'component_key is "owner/name:folder"; name is the folder.',
    ),
    NodeType(
        "JiraProject",
        ("key", "name", "site", "project_type", "archived", "url"),
        'A Jira project. key is the issue prefix ("SCRUM"); site is the Jira host ("acme.atlassian.net"), '
        "because two sites can have a project with the same key.",
    ),
    NodeType(
        "JiraIssue",
        ("key", "summary", "description", "status", "issue_type", "priority", "labels",
         "story_points", "site", "created_at", "updated_at", "resolved_at", "url"),
        'A story, task, bug or epic in Jira. key is readable ("SCRUM-52") but only unique per site, so '
        "name an issue as site + '/' + key. description is plain text, flattened from Atlassian Document "
        "Format. resolved_at is null while the issue is open.",
    ),
    NodeType(
        "JiraUser",
        ("display_name", "email_address", "account_type", "active"),
        "A Jira account. Atlassian account ids are the same across sites, so this is one node per person. "
        "email_address is only there when the person's privacy settings allow it. When it matches a "
        "commit email, SAME_PERSON_AS links the person's GitHub half (the (:User) node).",
    ),
    NodeType(
        "JiraBoard",
        ("jira_id", "name", "type", "site"),
        "An Agile board. type is scrum, kanban or simple. Its name is whatever someone typed "
        "when they made it (\"SCRUM board\" on one site), so never match a board by name to reach "
        "a project: follow FOR instead.",
    ),
    NodeType(
        "JiraSprint",
        ("jira_id", "name", "state", "goal", "start_date", "end_date", "complete_date", "site"),
        "state is future, active or closed. name is the site's own wording, e.g. \"SCRUM Sprint 2\", "
        "so match with toLower(s.name) CONTAINS 'sprint 2' rather than equality.",
    ),
)

_SCORE_PROPERTIES = ("score", "commit_count", "lines_changed", "review_count", "last_active")

RELATIONSHIPS: tuple[RelType, ...] = (
    RelType("Contributor", "AUTHORED", "Commit"),
    RelType("Commit", "MODIFIES", "File", ("status", "additions", "deletions", "previous_filename"),
            "status is added, modified, renamed or removed."),
    RelType("File", "BELONGS_TO", "Component"),
    RelType("Commit", "PARENT", "Commit", ("position",)),
    RelType("Contributor", "OPENED", "PullRequest"),
    RelType("Contributor", "REVIEWED", "PullRequest", ("state", "body", "submitted_at"),
            "One link per review event, so count DISTINCT pull requests. People also leave reviews on "
            "their own pull requests (replies to comments): leave those out with "
            "WHERE NOT (p)-[:OPENED]->(pr). state is APPROVED, CHANGES_REQUESTED, COMMENTED or DISMISSED."),
    RelType("Contributor", "COMMENTED_ON", "PullRequest", ("kind", "path", "body", "created_at"),
            "kind is conversation or review (a comment on a line; path is the file)."),
    RelType("PullRequest", "MERGED_AS", "Commit", (),
            "A merged pull request's merge commit. Pull requests are not linked to the commits they contain."),
    RelType("Contributor", "EXPERT_IN", "Component", _SCORE_PROPERTIES,
            "The component's experts only: people (not bots) with 2 or more commits there and a score "
            "of 0.10 or more. score is their share of the component's work, 0 to 1."),
    RelType("Contributor", "CONTRIBUTED_TO", "Component", _SCORE_PROPERTIES,
            "Everyone with any activity in the component, experts and bots included."),
    RelType("Commit", "IN", "Repository"),
    RelType("PullRequest", "IN", "Repository"),
    RelType("File", "IN", "Repository"),
    RelType("Component", "IN", "Repository"),
    RelType("Contributor", "OWNS", "Repository"),
    RelType("Contributor", "CONTRIBUTES_TO", "Repository", ("contributions",),
            "contributions is GitHub's commit count for them."),
    RelType("JiraIssue", "IN", "JiraProject"),
    RelType("JiraIssue", "PART_OF", "JiraIssue", (),
            "The issue's parent: an epic for a story, a task for a sub-task."),
    RelType("JiraUser", "REPORTED", "JiraIssue"),
    RelType("JiraUser", "ASSIGNED_TO", "JiraIssue", (),
            "The current assignee only; who it was before is in CHANGED."),
    RelType("JiraUser", "CREATED", "JiraIssue", (),
            "Who filed it, which is the reporter unless an import says otherwise."),
    RelType("JiraUser", "COMMENTED_ON", "JiraIssue", ("body", "created_at"),
            "One link per comment, so count them rather than DISTINCT."),
    RelType("JiraUser", "CHANGED", "JiraIssue", ("field", "from", "to", "changed_at"),
            "One link per changed field: who moved it, from which value to which. field is \"status\", "
            "\"assignee\", \"Sprint\", ..."),
    RelType("JiraUser", "LOGGED", "JiraIssue", ("seconds", "started_at"),
            "A worklog: time spent on the issue."),
    RelType("JiraIssue", "IN_SPRINT", "JiraSprint"),
    RelType("JiraSprint", "ON", "JiraBoard"),
    RelType("JiraBoard", "FOR", "JiraProject"),
    RelType("JiraUser", "SAME_PERSON_AS", "Contributor", (),
            "The same person's GitHub side, matched on the email address they committed with. The target "
            "is their (:Contributor) node, which is also labelled (:User). Only exists when Jira returned "
            "their email and a commit used it."),
)

TIPS: tuple[str, ...] = (
    "Dates (committed_at, created_at, merged_at, submitted_at, last_active, ...) are datetimes: "
    "compare them with datetime('2025-01-01') or datetime() - duration({months: 6}).",
    "For what someone works on, use CONTRIBUTED_TO, which covers all their activity in each component. "
    "Many people are an expert nowhere, so EXPERT_IN alone misses their work.",
    "Show a person as coalesce(p.name, p.login): some people have no name.",
    "Leave out bots with WHERE NOT coalesce(p.is_bot, false).",
    "Return names, numbers and IDs (contributor_id, sha, number, component_key), not whole nodes.",
    "To reach a Jira project's work, start from the project, never from a board name: "
    "(:JiraProject {key: 'SCRUM'})-[:FOR]-(:JiraBoard)<-[:ON]-(:JiraSprint)<-[:IN_SPRINT]-(:JiraIssue). "
    "FOR points board -> project, so match it undirected or from the board.",
    "A Jira issue key is unique only per site: name one as site + '/' + key when the answer crosses sites.",
    "Jira issues are a separate source from the repositories: nothing links an issue to a commit, so "
    "join the two through people (JiraUser)-[:SAME_PERSON_AS]-(:User), never by guessing. Join them only "
    "when the question also asks about commits, pull requests or code: many people have no SAME_PERSON_AS "
    "link, and then their commits can't be counted, which doesn't mean they have none.",
)


def _properties(names: tuple[str, ...]) -> str:
    return " {" + ", ".join(names) + "}" if names else ""


def render_schema() -> str:
    """The schema as text for a prompt or a tool description."""
    lines = ["Nodes:"]
    for node in NODES:
        lines.append(f"  (:{node.label}{_properties(node.properties)})")
        if node.about:
            lines.append(f"      {node.about}")
    lines.append("Relationships:")
    for rel in RELATIONSHIPS:
        lines.append(f"  ({rel.source})-[:{rel.type}{_properties(rel.properties)}]->({rel.target})")
        if rel.about:
            lines.append(f"      {rel.about}")
    lines.append("Tips:")
    lines.extend(f"  - {tip}" for tip in TIPS)
    return "\n".join(lines)


GRAPH_SCHEMA = render_schema()
