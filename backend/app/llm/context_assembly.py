"""Context assembly: turn retrieval results into what the answer step needs.

Produces three things, with no LLM call and no database access:
  text       -- compact, tagged facts the answer LLM is allowed to use
  citations  -- tag -> real ID lookup table, used to check the LLM's citations
  nodes/edges -- the traversal path shown in the graph explorer

Citation tags look like [Contributor1], [Commit2], [PR1]. They are short so the
LLM copies them reliably (it would mangle 40-char SHAs); `citations` maps each
tag back to the real ID. Only entities that actually appear in `text` get a tag.
"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from retrieval.models import (
    CommitHit,
    CommitRef,
    ContributorProfile,
    ContributorRef,
    ContributorRow,
    ExpertRow,
    IssueHit,
    IssueRef,
    JiraPerson,
    PullRequestHit,
    QueryResult,
)

CitationKind = Literal["contributor", "commit", "pr", "component", "file", "issue", "row"]

# Tag prefix per kind: [Contributor1], [Commit1], [PR1], [Component1], [File1], [Row1].
TAG_PREFIX: dict[str, str] = {
    "contributor": "Contributor",
    "commit": "Commit",
    "pr": "PR",
    "component": "Component",
    "file": "File",
    "issue": "Issue",
    "row": "Row",
}
TAG_PATTERN = r"(?:Contributor|Commit|PR|Component|File|Issue|Row)\d+"

NodeKind = Literal["topic", "contributor", "commit", "pr", "component", "file"]
EdgeType = Literal[
    "MATCHED",         # Topic -> Commit/PR (vector search hit)          {similarity}
    "AUTHORED",        # Contributor -> Commit
    "OPENED",          # Contributor -> PR
    "REVIEWED",        # Contributor -> PR                               {states}
    "INCLUDES",        # PR -> Commit
    "MODIFIES",        # Commit -> File
    "TOUCHES",         # Commit/PR -> Component (shortcut for MODIFIES -> File -> BELONGS_TO)
    "EXPERT_IN",       # Contributor -> Component                        {score, ...}
    "CONTRIBUTED_TO",  # Contributor -> Component, unranked activity     {commit_count, review_count}
]


class Citation(BaseModel):
    """One entry of the lookup table: what a tag like [Commit1] really points to."""

    label: str = Field(pattern=rf"^{TAG_PATTERN}$", description='Tag without brackets, e.g. "Commit1".')
    kind: CitationKind
    ref_id: str = Field(description="Real ID: contributor_id, full SHA, pr_key, component_key, file_key, or row index.")
    title: str = Field(description='Short readable name for the UI, e.g. "Ada Park" or a commit message.')


class PathNode(BaseModel):
    """A node in the graph explorer. `id` is the real ID so the frontend can link it."""

    id: str
    kind: NodeKind
    label: str = Field(description="Display text.")


class PathEdge(BaseModel):
    """A relationship in the graph explorer, between two PathNode ids."""

    source: str
    target: str
    type: EdgeType
    properties: dict[str, Any] = Field(default_factory=dict, description="e.g. {'score': 0.92} or {'states': ['APPROVED']}")


class AssembledContext(BaseModel):
    """Everything the answer step and the graph explorer need for one question."""

    text: str = Field(description="Tagged facts for the answer LLM. The only facts it may use.")
    citations: dict[str, Citation] = Field(default_factory=dict, description="Tag (without brackets) -> Citation.")
    nodes: list[PathNode] = Field(default_factory=list)
    edges: list[PathEdge] = Field(default_factory=list)
    omitted: dict[str, int] = Field(
        default_factory=dict,
        description="Items cut per section to fit the size limit, e.g. {'commits': 4}. Empty if nothing was cut.",
    )

    @model_validator(mode="after")
    def _keys_match_labels(self) -> "AssembledContext":
        for key, citation in self.citations.items():
            if key != citation.label:
                raise ValueError(f"citations key {key!r} does not match its label {citation.label!r}")
        return self


# --- Tag registry -------------------------------------------------------------------

class TagRegistry:
    """Hands out citation tags: the same entity always gets the same tag.

    Supports checkpoint/rollback so an item that turns out not to fit the size
    limit can be withdrawn together with any tags it created:

        mark = registry.checkpoint()
        lines = render(item, registry)      # may create new tags
        if too_big(lines):
            registry.rollback(mark)         # those tags never existed
    """

    def __init__(self) -> None:
        self._labels: dict[tuple[str, str], str] = {}  # (kind, ref_id) -> label
        self._citations: dict[str, Citation] = {}      # label -> Citation, in creation order
        self._counts: dict[str, int] = {}              # kind -> last number used

    def tag(self, kind: CitationKind, ref_id: str, title: str) -> str:
        """Return the tag (without brackets) for this entity, creating it on first sight."""

        #If we've seen this entity before, find out what tag we gave it and return it
        if label := self._labels.get((kind, ref_id)):
            return label
        #next number fot his kind of entity?
        number = self._counts.get(kind, 0) + 1
        #Create tag, prefix + numer -> Ex.) "Contributor1"
        label = f"{TAG_PREFIX[kind]}{number}"
        # Remember the counter
        self._counts[kind] = number
        #Remember who got this tag
        self._labels[(kind, ref_id)] = label
        #Add a row to the lookip table
        self._citations[label] = Citation(label=label, kind=kind, ref_id=ref_id, title=title)
        return label

    def checkpoint(self) -> int:
        return len(self._citations)

    def rollback(self, checkpoint: int) -> None:
        """Forget every tag created after `checkpoint`.

        Tags are removed newest first, so each kind's counter steps back with
        them and the next tag reuses the number: no gaps.
        """
        for label in reversed(list(self._citations)[checkpoint:]):
            citation = self._citations.pop(label)
            del self._labels[(citation.kind, citation.ref_id)]
            self._counts[citation.kind] -= 1

    @property
    def citations(self) -> dict[str, Citation]:
        return dict(self._citations)


# --- Section renderers --------------------------------------------------------------
# Each renderer formats one item as a few lines and tags every entity it mentions.
# They only format; deciding what fits the size limit happens in the assembler.

SUMMARY_CHARS = 200
TITLE_CHARS = 80
ROW_CHARS = 300
FILES_PER_COMMIT = 3
RECENT_COMMITS_IN_PROFILE = 3


def clip(text: str, limit: int) -> str:
    """Collapse whitespace and cut at a word boundary, adding "…" if shortened."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut[limit // 2:]:  # only back up to a space if that doesn't lose too much
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:") + "…"


GIT_TRAILER_RE = re.compile(r"^\s*(co-authored-by|signed-off-by|reviewed-by|acked-by|change-id)\s*:.*$",
                            re.IGNORECASE | re.MULTILINE)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def llm_safe(text: str | None) -> str:
    """Prepare free text from commits/PRs for the LLM: drop git trailer lines and hide email addresses.

    Everything in the context is sent to an outside AI service, which does not need anyone's
    email to answer. Emails stay available to the UI through the data, not through the LLM.
    """
    return EMAIL_RE.sub("[email]", GIT_TRAILER_RE.sub("", text or ""))


def _date(value: datetime | None) -> str:
    return value.date().isoformat() if value else "unknown"


def _local(key: str) -> str:
    """"owner/repo:cache/lru.py" -> "cache/lru.py"."""
    return key.split(":", 1)[-1]


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _person(reg: TagRegistry, person: ContributorRef) -> str:
    tag = reg.tag("contributor", person.contributor_id, person.display_name)
    return f"[{tag}] {person.display_name}" + (" (bot)" if person.is_bot else "")


def _component(reg: TagRegistry, component_key: str) -> str:
    tag = reg.tag("component", component_key, _local(component_key))
    return f"[{tag}] {_local(component_key)}"


def _subject(message: str) -> str:
    """A commit message's first line; the body and trailers below it are too long for a title."""
    return next((line for line in message.splitlines() if line.strip()), "")


def _commit_tag(reg: TagRegistry, commit: CommitRef) -> str:
    return reg.tag("commit", commit.sha, clip(_subject(commit.message), TITLE_CHARS))


def _topic_suffix(topic: str | None) -> str:
    return f' "{clip(topic, TITLE_CHARS)}"' if topic else " the topic"


# Headers

def render_profile_header(period: str | None = None) -> str:
    if period:
        return f"## Contributor profile (counts and recent commits from {period}; expertise and active dates from all history)"
    return "## Contributor profile"


def render_experts_header(reg: TagRegistry, component_key: str, period: str | None = None) -> str:
    all_history = " (scores, counts and last active dates from all history)" if period else ""
    return f"## Experts on {_component(reg, component_key)}{all_history}"


def render_contributors_header(reg: TagRegistry, component_key: str, total: int | None = None,
                               period: str | None = None) -> str:
    """`total`: how many contributors the component has, so the answer never has to count them."""
    count = f" ({_count(total, 'contributor')} in total)" if total is not None else ""
    return f"## Contributors to {_component(reg, component_key)}{_period_suffix(period)}{count}"


def _period_suffix(period: str | None) -> str:
    return f" from {period}" if period else ""


def render_prs_header(topic: str | None, period: str | None = None) -> str:
    return f"## Pull requests matching{_topic_suffix(topic)}{_period_suffix(period)}"


def render_commits_header(topic: str | None, period: str | None = None) -> str:
    return f"## Commits matching{_topic_suffix(topic)}{_period_suffix(period)}"


def render_earlier_commits_header(topic: str | None) -> str:
    """For the latest matches from outside the time limit, when nothing inside it matched."""
    return f"## Latest commits matching{_topic_suffix(topic)}, from outside the time limit"


def render_issues_header(topic: str | None, period: str | None = None) -> str:
    return f"## Jira issues matching{_topic_suffix(topic)}{_period_suffix(period)}"


def render_person_issues_header(person: str | None) -> str:
    return (f"## Jira issues for {person}" if person else "## Jira issues for the person asked about") + \
        " (assigned to them or filed by them)"


def render_query_header(result: QueryResult) -> str:
    """The heading, then the query itself: rows mean little without knowing what was asked for."""
    heading = "## Query results" + (" (more rows existed and were cut)" if result.truncated else "")
    return f"{heading}\nFrom this query, written for the question:\n```cypher\n{llm_safe(result.query).strip()}\n```"


# Items

def render_profile(p: ContributorProfile, reg: TagRegistry) -> list[str]:
    """With a time limit (period_components set), the counts and recent commits are the period's."""
    who = _person(reg, p.contributor)
    login = f" (@{p.contributor.github_login})" if p.contributor.github_login else ""
    timed = p.period_components is not None
    counts = f"{_count(p.commit_count, 'commit')} · {_count(p.pr_count, 'PR')} · {_count(p.review_count, 'PR review')}"
    lines = [
        f"{who}{login} · active {_date(p.first_active)} to {_date(p.last_active)}"
        + (f" (all history) · in the period: {counts}" if timed else f" · {counts}")
    ]
    if p.other_names:
        lines.append("  also appears in git as: " + ", ".join(llm_safe(n) for n in p.other_names))
    if timed:
        parts = [f"{_component(reg, r.component_key)} ({_count(r.commit_count, 'commit')}, "
                 f"{_count(r.review_count, 'PR review')})" for r in p.period_components]
        lines.append("  in the period worked on: " + (", ".join(parts) if parts else "nothing"))
        if len(parts) > 1:  # so the answer doesn't add them up and find they exceed the totals
            lines.append("  (a commit or pull request that changed several components counts once for each)")
    if p.top_components:
        parts = [f"{_component(reg, r.component_key)} (score {r.score:.2f}, {_count(r.commit_count, 'commit')})"
                 for r in p.top_components]
        lines.append(f"  expert in{' (all history)' if timed else ''}: " + ", ".join(parts))
    elif p.other_components:
        lines.append(f"  expert in{' (all history)' if timed else ''}: no component")
    if p.other_components:
        parts = [f"{_component(reg, r.component_key)} ({_count(r.commit_count, 'commit')}, "
                 f"{_count(r.review_count, 'PR review')})" for r in p.other_components]
        lines.append(f"  also worked on{' (all history)' if timed else ''}: " + ", ".join(parts))
    for c in p.recent_commits[:RECENT_COMMITS_IN_PROFILE]:
        lines.append(f"  recent{' (in the period)' if timed else ''}: [{_commit_tag(reg, c)}] {_date(c.committed_at)} "
                     f"{clip(llm_safe(c.message), TITLE_CHARS)}")
    if p.other_matches:
        others = ", ".join(_person(reg, m) for m in p.other_matches)
        lines.append(f"  Note: the name lookup also matched {others}. Mention this ambiguity.")
    return lines


def render_expert(row: ExpertRow, reg: TagRegistry) -> list[str]:
    return [
        f"- {_person(reg, row.contributor)}: score {row.score:.2f} · {_count(row.commit_count, 'commit')} · "
        f"{row.lines_changed} lines · {_count(row.review_count, 'PR review')} · last active {_date(row.last_active)}"
    ]


def render_contributor(row: ContributorRow, reg: TagRegistry) -> list[str]:
    return [
        f"- {_person(reg, row.contributor)}: {_count(row.commit_count, 'commit')} · "
        f"{row.lines_changed} lines · {_count(row.review_count, 'PR review')} · last active {_date(row.last_active)}"
    ]


def _merged_as(pr: PullRequestHit, reg: TagRegistry, commit: CommitHit | None) -> str:
    """How a merged pull request reached the code.

    " as [Commit1] b2701e2" when its one commit also matched the topic (a squash merge: the same
    change, listed once, here, so it can still be cited and drawn), " as b2701e2" when that commit
    didn't match, " with 3 commits" for a merged branch, "" if none are known.
    """
    if commit is not None:
        return f" as [{_commit_tag(reg, commit)}] {commit.sha[:7]}"
    if len(pr.commit_shas) == 1:
        return f" as {pr.commit_shas[0][:7]}"
    return f" with {len(pr.commit_shas)} commits" if pr.commit_shas else ""


def render_pr(pr: PullRequestHit, reg: TagRegistry, merged_as: CommitHit | None = None) -> list[str]:
    """`merged_as` is the matching commit this pull request became, if it is one (see split_repeats)."""
    tag = reg.tag("pr", pr.pr_key, clip(pr.title, TITLE_CHARS))
    status = (f"merged {_date(pr.merged_at)}{_merged_as(pr, reg, merged_as)}" if pr.merged_at
              else f"opened {_date(pr.created_at)}, not merged")
    components = ", ".join(_component(reg, k) for k in pr.component_keys)
    lines = [
        f'- [{tag}] #{pr.number} "{clip(llm_safe(pr.title), TITLE_CHARS)}" by {_person(reg, pr.author)}, '
        f"{status} (similarity {pr.similarity:.2f})" + (f" → {components}" if components else "")
    ]
    # One line per reviewer, listing all their review states in order.
    states: dict[str, list[str]] = {}
    people: dict[str, ContributorRef] = {}
    for review in pr.reviewers:
        states.setdefault(review.contributor_id, []).append(review.state)
        people.setdefault(review.contributor_id, review)
    if people:
        reviews = "; ".join(f"{_person(reg, people[pid])} ({', '.join(states[pid])})" for pid in people)
        lines.append(f"  reviews: {reviews}")
    else:
        lines.append("  reviews: none")
    if pr.summary:
        lines.append(f"  summary: {clip(llm_safe(pr.summary), SUMMARY_CHARS)}")
    return lines


def render_commit(c: CommitHit, reg: TagRegistry) -> list[str]:
    tag = _commit_tag(reg, c)
    components = ", ".join(_component(reg, k) for k in c.component_keys)
    lines = [
        f"- [{tag}] {c.sha[:7]} by {_person(reg, c.author)}, {_date(c.committed_at)} "
        f"(similarity {c.similarity:.2f})" + (f" → {components}" if components else "")
    ]
    if c.summary:
        lines.append(f"  summary: {clip(llm_safe(c.summary), SUMMARY_CHARS)}")
    else:
        lines.append(f"  message: {clip(llm_safe(c.message), SUMMARY_CHARS)}")
    if c.file_keys:
        files = [f"[{reg.tag('file', k, _local(k))}] {_local(k)}" for k in c.file_keys[:FILES_PER_COMMIT]]
        extra = len(c.file_keys) - FILES_PER_COMMIT
        lines.append("  files: " + ", ".join(files) + (f", +{_count(extra, 'more file')}" if extra > 0 else ""))
    return lines


ISSUE_DESCRIPTION_CHARS = 300

# How to say the person's part in an issue, when it came from their own list.
_RELATION = {"assigned": "are assigned it", "reported": "filed it", "created": "filed it"}


def _issue_person(reg: TagRegistry, person: JiraPerson | None, role: str) -> str:
    """Who is on the issue, with their GitHub login when we know it, tagged like any person."""
    if person is None:
        return f"{role} nobody"
    tag = reg.tag("contributor", person.account_id, person.name)
    linked = f", GitHub {person.github_login}" if person.github_login else ""
    return f"{role} [{tag}] {person.name}{linked}"


def render_issue(issue: IssueHit, reg: TagRegistry) -> list[str]:
    tag = reg.tag("issue", issue.issue_key, issue.key)
    state = ", ".join(part for part in (issue.issue_type, issue.status, issue.priority) if part)
    lines = [
        f"- [{tag}] {issue.key} in {issue.project_key} "
        f"({issue.site}), {_date(issue.created_at)}"
        + (f", in {issue.sprint}" if issue.sprint else "")
        + (f", resolved {_date(issue.resolved_at)}" if issue.resolved_at else "")
        + (f" (match {issue.score:.2f})")
    ]
    lines.append(f"  summary: {clip(llm_safe(issue.summary), SUMMARY_CHARS)}")
    if issue.description:
        lines.append(f"  description: {clip(llm_safe(issue.description), ISSUE_DESCRIPTION_CHARS)}")
    people = [_issue_person(reg, issue.assignee, "assigned to"), _issue_person(reg, issue.reporter, "reported by")]
    lines.append("  " + "; ".join(people) + (f"; {state}" if state else "")
                 + (f"; they {_RELATION[issue.relation]}" if issue.relation in _RELATION else ""))
    if issue.labels:
        lines.append("  labels: " + ", ".join(clip(llm_safe(label), 40) for label in issue.labels[:6]))
    return lines


def render_row(row: dict[str, Any], index: int, reg: TagRegistry) -> list[str]:
    """`index` is the row's 1-based position in the query result; rows have no real ID."""
    body = clip(llm_safe(json.dumps(row, separators=(",", ":"), default=str)), ROW_CHARS)
    tag = reg.tag("row", str(index), clip(body, TITLE_CHARS))
    return [f"- [{tag}] {body}"]


def render_query_failure(result: QueryResult) -> list[str]:
    """A failed run_cypher is reported as a failure, never as data."""
    return [f"Query failed ({result.error.kind}): {clip(result.error.message, SUMMARY_CHARS)}"]


# --- Assembler ----------------------------------------------------------------------

DEFAULT_MAX_CHARS = 6000  # ~1500 tokens; tune once the LLM is chosen
NOTE_CHARS = 200
NOTES_HEADER = "## Notes"
EMPTY_CONTEXT = "No relevant data was found in the repository graph."
ALL_OMITTED = "Data was found but none of it fit the size limit."


@dataclass
class _Section:
    name: str                                          # key in AssembledContext.omitted
    unit: str                                          # singular noun for "+N more ..." notes
    header: Callable[[TagRegistry], str]
    items: list[Any]                                   # most relevant first
    render: Callable[[Any, TagRegistry], list[str]]


def _group_by_component(rows: Iterable[ContributorRow]) -> dict[str, list]:
    groups: dict[str, list] = {}
    for row in rows:
        groups.setdefault(row.component_key, []).append(row)
    return groups


def _sections(topic, profile, experts, contributors, pr_hits, commit_hits, cypher,
              period=None, earlier_commit_hits=(), issue_hits=(), person_issues=(),
              person=None, merged_as=None) -> list[_Section]:
    """All sections in priority order: people first, raw query rows last."""
    sections: list[_Section] = []
    if profile:
        sections.append(_Section("profile", "profile", lambda reg: render_profile_header(period), [profile], render_profile))
    if person_issues:
        # Right after the person: what they are on the hook for explains their commits.
        sections.append(_Section("person_issues", "issue", lambda reg: render_person_issues_header(person),
                                 list(person_issues), render_issue))
    for key, rows in _group_by_component(experts).items():
        sections.append(_Section("experts", "expert", lambda reg, k=key: render_experts_header(reg, k, period),
                                 rows, render_expert))
    for key, rows in _group_by_component(contributors).items():
        sections.append(_Section("contributors", "contributor",
                                 lambda reg, k=key, n=len(rows): render_contributors_header(reg, k, n, period),
                                 rows, render_contributor))
    if pr_hits:
        carried = merged_as or {}
        sections.append(_Section("pull_requests", "pull request", lambda reg: render_prs_header(topic, period),
                                 list(pr_hits), lambda pr, reg: render_pr(pr, reg, carried.get(pr.pr_key))))
    if issue_hits:
        # Issues come before commits: what was asked for explains why the commits exist.
        sections.append(_Section("issues", "issue", lambda reg: render_issues_header(topic, period),
                                 list(issue_hits), render_issue))
    if commit_hits:
        sections.append(_Section("commits", "commit", lambda reg: render_commits_header(topic, period),
                                 list(commit_hits), render_commit))
    if earlier_commit_hits:  # named "commits" too, so they appear in the graph like any matching commit
        sections.append(_Section("commits", "commit", lambda reg: render_earlier_commits_header(topic),
                                 list(earlier_commit_hits), render_commit))
    if cypher is not None:
        header = lambda reg: render_query_header(cypher)  # noqa: E731
        if not cypher.ok:
            sections.append(_Section("rows", "row", header, [cypher], lambda r, reg: render_query_failure(r)))
        elif not cypher.rows:
            sections.append(_Section("rows", "row", header, [cypher], lambda r, reg: ["Query returned no rows."]))
        else:
            sections.append(_Section("rows", "row", header, list(enumerate(cypher.rows, 1)),
                                     lambda pair, reg: render_row(pair[1], pair[0], reg)))
    return sections


def split_repeats(pr_hits: list[PullRequestHit],
                  commit_hits: list[CommitHit]) -> tuple[list[CommitHit], dict[str, CommitHit]]:
    """(the commits to list on their own, {pr_key: the matching commit that pull request became}).

    A squash merge turns a pull request into one commit, so a topic search often finds the same
    change twice; listing both wastes space and makes answers count the work twice. So a merged
    pull request with exactly one commit carries it: its line names and tags the commit, and the
    commit isn't listed again. A commit by someone other than the pull request's author is
    listed, since it credits another person, and so are the commits of a merged branch: each is
    one part of the change, with its own files.
    """
    became = {pr.commit_shas[0]: pr for pr in pr_hits if pr.merged_at and len(pr.commit_shas) == 1}
    listed, carried = [], {}
    for commit in commit_hits:
        pr = became.get(commit.sha)
        if pr is not None and pr.author.contributor_id == commit.author.contributor_id:
            carried[pr.pr_key] = commit
        else:
            listed.append(commit)
    return listed, carried


def without_repeats(pr_hits: list[PullRequestHit], commit_hits: list[CommitHit]) -> list[CommitHit]:
    """The commits to list on their own: those that aren't the same change as a listed pull request."""
    return split_repeats(pr_hits, commit_hits)[0]


def _join(blocks: list[list[str]]) -> str:
    return "\n\n".join("\n".join(block) for block in blocks)


def _more_note(n: int, unit: str) -> str:
    return f"  (+{n} more {unit}{'' if n == 1 else 's'} omitted to fit the size limit)"


def assemble_context(
    *,
    topic: str | None = None,
    profile: ContributorProfile | None = None,
    experts: Iterable[ExpertRow] = (),
    contributors: Iterable[ContributorRow] = (),
    pr_hits: Iterable[PullRequestHit] = (),
    commit_hits: Iterable[CommitHit] = (),
    cypher: QueryResult | None = None,
    notes: Iterable[str] = (),
    period: str | None = None,
    earlier_commit_hits: Iterable[CommitHit] = (),
    issue_hits: Iterable[IssueHit] = (),
    person_issues: Iterable[IssueHit] = (),
    max_chars: int = DEFAULT_MAX_CHARS,
) -> AssembledContext:
    """Turn retrieval results into tagged text + citation table, within `max_chars`.

    `notes` are caveats for the LLM (e.g. a time limit that could not be
    applied). They come first, are never cut, carry no tags, and their space is
    set aside before the data is added. Notes alone do not count as data.

    `period` ("2026-05-12 to today") names the time limit the searches kept to, in
    their headings. `earlier_commit_hits` are the latest matches from outside it,
    given when nothing inside it matched, under their own heading.

    A commit that is the same change as a listed pull request isn't listed again: the pull
    request's line names and tags it (see split_repeats).

    Sections are filled in priority order (profile, the person's Jira issues, experts,
    contributors, PRs, Jira issues matching the topic, commits, query rows), items in the
    order given (callers pass most relevant first). An item is never cut in half: if it
    does not fit, it and the rest of
    its section are dropped, its tags are withdrawn, and a "+N more" note is added.
    Space for that note is reserved up front, so the text never exceeds `max_chars`.
    """
    reg = TagRegistry()
    blocks: list[list[str]] = []
    omitted: dict[str, int] = {}
    shown_items: dict[str, list[Any]] = {}  # section name -> items that made it into the text

    pr_hits = list(pr_hits)
    commit_hits, merged_as = split_repeats(pr_hits, list(commit_hits))
    note_lines = [f"- {clip(note, NOTE_CHARS)}" for note in notes if note.strip()]
    notes_text = "\n".join([NOTES_HEADER, *note_lines]) if note_lines else ""
    data_budget = max_chars - (len(notes_text) + 2 if notes_text else 0)  # +2 for the blank line after notes

    def fits(candidate: list[list[str]], reserve: int = 0) -> bool:
        return len(_join(candidate)) + reserve <= data_budget

    for section in _sections(
        topic, profile, list(experts), list(contributors), list(pr_hits), list(commit_hits), cypher,
        period, list(earlier_commit_hits), list(issue_hits), list(person_issues),
        profile.contributor.display_name if profile else None, merged_as,
    ):
        section_mark = reg.checkpoint()
        lines = [section.header(reg)]
        shown = 0
        for i, item in enumerate(section.items):
            item_mark = reg.checkpoint()
            candidate = lines + section.render(item, reg)
            remaining = len(section.items) - i - 1
            reserve = len(_more_note(remaining, section.unit)) + 1 if remaining else 0
            if not fits(blocks + [candidate], reserve):
                reg.rollback(item_mark)
                break
            lines, shown = candidate, shown + 1

        dropped = len(section.items) - shown
        if dropped:
            omitted[section.name] = omitted.get(section.name, 0) + dropped
        if shown:
            if dropped:
                lines.append(_more_note(dropped, section.unit))
            blocks.append(lines)
            shown_items.setdefault(section.name, []).extend(section.items[:shown])
        else:
            reg.rollback(section_mark)  # header-only tags (e.g. its component) must go too
            note = [f"({_count(dropped, section.unit)} omitted to fit the size limit)"]
            if fits(blocks + [note]):
                blocks.append(note)

    if blocks:
        text = _join(blocks)
    else:
        text = ALL_OMITTED if omitted else EMPTY_CONTEXT
    if notes_text:
        text = f"{notes_text}\n\n{text}"
    citations = reg.citations
    nodes, edges = _build_path(topic, shown_items, citations, {c.sha for c in merged_as.values()})
    return AssembledContext(text=text, citations=citations, nodes=nodes, edges=edges, omitted=omitted)


# --- Traversal path -----------------------------------------------------------------

class _PathBuilder:
    """Collects nodes/edges, only for entities that are cited (i.e. visible in the text)."""

    def __init__(self, topic: str | None, citations: dict[str, Citation], by_hash: Iterable[str] = ()) -> None:
        self._cited = {(c.kind, c.ref_id): c for c in citations.values()}
        self._topic = topic or "search topic"
        # Commits a pull request carries: a squash commit's message is the pull request's title, so
        # labelled by message the two nodes would read alike. The commit shows its short hash instead.
        self._by_hash = set(by_hash)
        self.nodes: dict[str, PathNode] = {}
        self.edges: dict[tuple[str, str, str], PathEdge] = {}

    def _node(self, kind: str, ref_id: str) -> str | None:
        """Add the node if it is visible; return its id, or None if it is not."""
        if kind == "topic":
            node_id = f"topic:{self._topic}"
            self.nodes.setdefault(node_id, PathNode(id=node_id, kind="topic", label=self._topic))
            return node_id
        citation = self._cited.get((kind, ref_id))
        if citation is None:
            return None
        label = ref_id[:7] if kind == "commit" and ref_id in self._by_hash else citation.title
        self.nodes.setdefault(ref_id, PathNode(id=ref_id, kind=kind, label=label))
        return ref_id

    def edge(self, source: tuple[str, str], type_: str, target: tuple[str, str], **properties: Any) -> None:
        """Add source -type-> target if both ends are visible. Duplicate edges keep the first properties."""
        if not (self._cited_or_topic(source) and self._cited_or_topic(target)):
            return
        src, dst = self._node(*source), self._node(*target)
        self.edges.setdefault((src, dst, type_), PathEdge(source=src, target=dst, type=type_, properties=properties))

    def review(self, reviewer_id: str, pr_key: str, state: str) -> None:
        """REVIEWED edges collect every review state instead of keeping only the first."""
        self.edge(("contributor", reviewer_id), "REVIEWED", ("pr", pr_key), states=[])
        edge = self.edges.get((reviewer_id, pr_key, "REVIEWED"))
        if edge is not None:
            edge.properties["states"].append(state)

    def _cited_or_topic(self, end: tuple[str, str]) -> bool:
        return end[0] == "topic" or end in self._cited


def _build_path(
    topic: str | None, shown: dict[str, list[Any]], citations: dict[str, Citation], by_hash: Iterable[str] = ()
) -> tuple[list[PathNode], list[PathEdge]]:
    """Build the graph-explorer path from the items that were actually shown to the LLM.

    `by_hash` are commits labelled by their short hash: those a listed pull request carries.
    """
    path = _PathBuilder(topic, citations, by_hash)
    TOPIC = ("topic", "")

    for p in shown.get("profile", []):
        person = ("contributor", p.contributor.contributor_id)
        for row in p.top_components:
            path.edge(person, "EXPERT_IN", ("component", row.component_key),
                      score=row.score, commit_count=row.commit_count, review_count=row.review_count)
        for row in p.other_components:
            path.edge(person, "CONTRIBUTED_TO", ("component", row.component_key),
                      commit_count=row.commit_count, review_count=row.review_count)
        for c in p.recent_commits[:RECENT_COMMITS_IN_PROFILE]:
            path.edge(person, "AUTHORED", ("commit", c.sha))

    for row in shown.get("experts", []):
        path.edge(("contributor", row.contributor.contributor_id), "EXPERT_IN", ("component", row.component_key),
                  score=row.score, commit_count=row.commit_count, review_count=row.review_count)

    for row in shown.get("contributors", []):
        if (row.contributor.contributor_id, row.component_key, "EXPERT_IN") in path.edges:
            continue  # the expert link already says it; a second line on top of it would only clutter the graph
        path.edge(("contributor", row.contributor.contributor_id), "CONTRIBUTED_TO", ("component", row.component_key),
                  commit_count=row.commit_count, review_count=row.review_count)

    for pr in shown.get("pull_requests", []):
        node = ("pr", pr.pr_key)
        path.edge(TOPIC, "MATCHED", node, similarity=round(pr.similarity, 2))
        path.edge(("contributor", pr.author.contributor_id), "OPENED", node)
        for review in pr.reviewers:
            path.review(review.contributor_id, pr.pr_key, review.state)
        for sha in pr.commit_shas:
            path.edge(node, "INCLUDES", ("commit", sha))  # only if that commit is shown too
        for key in pr.component_keys:
            path.edge(node, "TOUCHES", ("component", key))

    for c in shown.get("commits", []):
        node = ("commit", c.sha)
        path.edge(TOPIC, "MATCHED", node, similarity=round(c.similarity, 2))
        path.edge(("contributor", c.author.contributor_id), "AUTHORED", node)
        for key in c.component_keys:
            path.edge(node, "TOUCHES", ("component", key))
        for key in c.file_keys:
            path.edge(node, "MODIFIES", ("file", key))  # only the files that were listed

    return list(path.nodes.values()), list(path.edges.values())
