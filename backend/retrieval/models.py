"""Pydantic return models for the retrieval layer.

These models are the contract between retrieval, the LLM layer, and the API.
Every field must be producible from the Neo4j graph that ingestion builds.
Change them deliberately and tell the team.

ID conventions (these strings become citation IDs, so they must be stable):
  contributor_id  -- Contributor.contributor_id, assigned by identity resolution
  sha             -- full 40-char commit SHA
  pr_key          -- "owner/repo#number"
  file_key        -- "owner/repo:path/to/file.py"
  component_key   -- "owner/repo:component" (component = top-level folder)
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

QueryErrorKind = Literal[
    "rejected",    # blocked before or by the database: write keyword, procedure call, read-only violation
    "syntax",      # Neo4j could not parse the query
    "timeout",     # query exceeded the transaction timeout
    "connection",  # Neo4j unreachable, bad credentials, or driver not configured
    "database",    # any other Neo4j error (unknown label/property type errors, etc.)
    "internal",    # unexpected bug in our code; details are logged
    "scope",       # never run: it doesn't keep to the project the question is limited to
]

# GitHub review states we keep. PENDING (unsubmitted draft) reviews are not ingested.
ReviewState = Literal["APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"]


# --- Cypher runner --------------------------------------------------------------

class QueryError(BaseModel):
    """Why a Cypher query did not produce results."""

    kind: QueryErrorKind
    message: str = Field(description="Human/LLM-readable explanation. Safe to show the LLM so it can retry.")


class QueryResult(BaseModel):
    """Outcome of running one read-only Cypher query.

    Exactly one of these holds:
      ok=True  -> `columns`/`rows` hold the data, `error` is None
      ok=False -> `error` explains why, `rows` is empty
    """

    ok: bool
    query: str = Field(description="The query as actually sent to Neo4j (after LIMIT injection), or as received if rejected.")
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="One dict per record. Nodes become property dicts; dates become ISO-8601 strings.",
    )
    truncated: bool = Field(default=False, description="True if more rows existed than the row cap allowed.")
    error: QueryError | None = None


# --- People -----------------------------------------------------------------------

class ContributorRef(BaseModel):
    """Minimal pointer to a Contributor node. Embedded wherever a person appears."""

    contributor_id: str = Field(description="Stable ID from identity resolution. Citation ID for this person.")
    display_name: str = Field(description="Best human-readable name after merging aliases.")
    github_login: str | None = Field(default=None, description="GitHub username, if any identity has one.")
    is_bot: bool = Field(default=False, description="True for automation accounts (dependabot, CI bots).")


class ReviewerRef(ContributorRef):
    """A contributor who submitted a review on a pull request."""

    state: ReviewState = Field(description="Review outcome. CHANGES_REQUESTED/COMMENTED usually show more engagement than APPROVED.")
    submitted_at: datetime | None = None


# --- Topic search hits ------------------------------------------------------------

class CommitRef(BaseModel):
    """One commit and where it sits in the graph (author, files, components)."""

    sha: str = Field(description="Full commit SHA. Citation ID for this commit.")
    repo: str = Field(description='"owner/repo"')
    message: str = Field(description="Commit message as written by the author.")
    summary: str | None = Field(default=None, description="LLM-generated plain-English summary; None if not summarized yet.")
    committed_at: datetime
    author: ContributorRef
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    file_keys: list[str] = Field(default_factory=list, description="Files modified (Commit-[:MODIFIES]->File).")
    component_keys: list[str] = Field(default_factory=list, description="Components those files belong to (File-[:BELONGS_TO]->Component).")


class CommitHit(CommitRef):
    """A commit returned by vector search, with how well it matched the topic."""

    similarity: float = Field(ge=0.0, le=1.0, description="Vector-index similarity of the commit summary to the topic; 1 = identical.")


class PullRequestRef(BaseModel):
    """One pull request with its author, reviewers, commits and components."""

    pr_key: str = Field(description='"owner/repo#number". Citation ID for this PR.')
    repo: str = Field(description='"owner/repo"')
    number: int
    title: str
    summary: str | None = Field(default=None, description="LLM-generated plain-English summary; None if not summarized yet.")
    created_at: datetime
    merged_at: datetime | None = Field(default=None, description="None if the PR was closed without merging or is still open.")
    author: ContributorRef = Field(description="Who opened the PR (Contributor-[:OPENED]->PullRequest).")
    reviewers: list[ReviewerRef] = Field(default_factory=list, description="One entry per submitted review (Contributor-[:REVIEWED]->PullRequest).")
    commit_shas: list[str] = Field(default_factory=list, description="Commits in the PR (PullRequest-[:INCLUDES]->Commit). May be empty for squash merges.")
    component_keys: list[str] = Field(default_factory=list, description="Components touched by the PR's changed files.")


class PullRequestHit(PullRequestRef):
    """A pull request returned by vector search, with how well it matched the topic."""

    similarity: float = Field(ge=0.0, le=1.0, description="Vector-index similarity of the PR summary to the topic; 1 = identical.")


# --- Jira issues -------------------------------------------------------------------

class JiraPerson(BaseModel):
    """A Jira account, and the GitHub account it was matched to by email, when there is one."""

    account_id: str = Field(description="Jira's accountId. Citation ID for this person.")
    name: str = Field(description="Display name in Jira.")
    github_login: str | None = Field(
        default=None,
        description="The GitHub account whose commit email matches this Jira account's email, if any.",
    )


class IssueRef(BaseModel):
    """One Jira issue and where it sits: its project, its people, and how it matched."""

    issue_key: str = Field(
        description='"<site>/<KEY>", e.g. "acme.atlassian.net/SCRUM-52". Citation ID for this issue: '
                    "a bare key such as SCRUM-52 is not unique when several Jira sites are ingested."
    )
    key: str = Field(description='The key as people say it, e.g. "SCRUM-52".')
    site: str = Field(description='The Jira site host, e.g. "acme.atlassian.net".')
    project_key: str = Field(description='The project, e.g. "SCRUM".')
    summary: str
    description: str | None = Field(default=None, description="Plain text, flattened from Atlassian Document Format.")
    status: str | None = Field(default=None, description='Workflow status as configured, e.g. "In Progress".')
    issue_type: str | None = Field(default=None, description='e.g. "Story", "Bug", "Sub-task".')
    priority: str | None = None
    labels: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime | None = None
    resolved_at: datetime | None = Field(default=None, description="None while the issue is open.")
    assignee: JiraPerson | None = None
    reporter: JiraPerson | None = None
    url: str | None = Field(default=None, description="The browse URL, for the UI to link to.")


class IssueHit(IssueRef):
    """An issue returned by a search, with how well it matched."""

    score: float = Field(ge=0.0, description="Full-text match score from the graph index; higher = better match.")
    relation: str | None = Field(
        default=None,
        description='Only on a person\'s own issues: "assigned", "reported" or "created". None for a topic search.',
    )
    sprint: str | None = Field(
        default=None,
        description="Only on issues found through a sprint, e.g. \"SCRUM Sprint 2\": the sprint they are in.",
    )


# --- Component / contributor activity --------------------------------------------

class ContributorRow(BaseModel):
    """Raw activity of one contributor inside one component (no ranking)."""

    contributor: ContributorRef
    component_key: str
    commit_count: int = Field(ge=0, description="Non-excluded commits touching files in this component.")
    lines_changed: int = Field(ge=0, description="Additions + deletions in this component.")
    review_count: int = Field(default=0, ge=0, description="Reviews on PRs that touched this component.")
    last_active: datetime | None = Field(default=None, description="Most recent commit or review in this component.")


class ExpertRow(ContributorRow):
    """Contributor activity in a component plus the computed expertise score (EXPERT_IN)."""

    score: float = Field(ge=0.0, description="EXPERT_IN.score; higher = more expertise. Scale is defined by the expertise scorer (TBD).")


class ContributorProfile(BaseModel):
    """Everything we know about one contributor, for "what does X work on?" questions."""

    contributor: ContributorRef
    first_active: datetime | None = None
    last_active: datetime | None = None
    commit_count: int = Field(default=0, ge=0, description="Non-excluded commits across all components (in the time limit, if one was given).")
    pr_count: int = Field(default=0, ge=0, description="Pull requests opened (in the time limit, if one was given).")
    review_count: int = Field(default=0, ge=0, description="Reviews submitted (in the time limit, if one was given).")
    top_components: list[ExpertRow] = Field(default_factory=list, description="Components this person is an expert in, most relevant first.")
    other_components: list[ContributorRow] = Field(
        default_factory=list,
        description="Other components they worked on without being an expert there, most active first.",
    )
    other_names: list[str] = Field(
        default_factory=list,
        description='Other names they appear under, e.g. git author names on their commits ("Preslav Mihaylov").',
    )
    period_components: list[ContributorRow] | None = Field(
        default=None,
        description="Only with a time limit: the components they changed or reviewed in it, with its counts, "
                    "most active first. None when no time limit was given.",
    )
    recent_commits: list[CommitRef] = Field(default_factory=list, description="Latest non-excluded commits, newest first (in the time limit, if one was given).")
    other_matches: list[ContributorRef] = Field(
        default_factory=list,
        description="Other contributors whose name also matched the lookup. Non-empty means the name was ambiguous.",
    )
