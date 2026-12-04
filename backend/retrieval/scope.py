"""What a question may be answered from: the sources selected in the app.

The header of the app lists the repositories and Jira projects a question is about.
That selection is the `Scope` the pipeline carries: every lookup that can be pointed at
one source is pointed at the selection, so an answer about one repository never quotes
another one's commits.

With no selection (`Scope()`), every lookup behaves as before: it answers across
everything in the graph, and the classifier's own `repo` guess still narrows a search.

What is scoped today
  - topic search over commits and pull requests (retrieval.vector_search)
  - component names, and so expert and contributor lookups, which resolve through a
    component of one repository (retrieval.traversal)
  - Jira: a topic search of issues (retrieval.issues), and a person's own issues. A
    selection with repositories but no Jira projects does not touch Jira at all, so
    "answer only about acme/shop" cannot quote a ticket.
  - graph queries the LLM writes (app/llm/chain.retrieve_by_query): the selection reaches
    the query as $repos and $jira_projects, the writer is told to keep to them, and
    query_scope_problem() below refuses, before it runs, a query that reads repository or
    Jira data without them. Two refusals in a row end the question with a reply saying so.

What is not
  - person profiles and activity counts: the graph stores them per person across every
    repository, so narrowing them to a repository would need those counts recomputed.
    That includes the lookup that turns a name in the question into a person's ID before
    a query is written: its result shows in the evidence, but the answer uses only the ID.
"""

import re
from dataclasses import dataclass

from retrieval.cypher_runner import code_without_literals


def allowed(repo=None, repos=None):
    """
    The repositories a lookup may use: the explicit list if given, else the single
    repository, else None (no limit). One place so every lookup reads it the same way.
    """
    if repos:
        return tuple(repos)
    return (repo,) if repo else None


@dataclass(frozen=True)
class Scope:
    """The selected sources. Empty means everything."""

    repos: tuple = ()
    jira_projects: tuple = ()

    def __post_init__(self):
        # Accept lists from callers (and from the HTTP request) without mutating them.
        object.__setattr__(self, "repos", tuple(r for r in self.repos or () if r))
        object.__setattr__(self, "jira_projects", tuple(j for j in self.jira_projects or () if j))

    @classmethod
    def from_selection(cls, repos=None, jira_projects=None):
        return cls(repos=tuple(repos or ()), jira_projects=tuple(jira_projects or ()))

    @classmethod
    def from_ids(cls, ids):
        """
        Split ids from the sources registry into repositories and Jira projects.

        A Jira id is "<host>/<KEY>" and a repository id is "<owner>/<name>", so a first
        part containing a dot (the Jira host) identifies a Jira project. Prefer
        from_selection when the caller already knows the kind, as the HTTP API does.
        """
        repos, projects = [], []
        for source_id in ids or ():
            first, _, _rest = (source_id or "").partition("/")
            (projects if "." in first else repos).append(source_id)
        return cls(repos=tuple(repos), jira_projects=tuple(projects))

    @property
    def is_everything(self):
        return not self.repos and not self.jira_projects

    def allows_repo(self, repo):
        return not self.repos or repo in self.repos

    def constrain(self, plan):
        """
        Apply the selection to the classifier's plan.

        The selection is what the question is about, so it outranks the classifier's guess:
        with one repository selected, that repository is used even when the question names
        another; with several, a guess outside the selection is dropped and the search runs
        over all of them. Without a selection the plan is returned untouched.
        """
        if not self.repos:
            return plan
        if len(self.repos) == 1:
            if plan.repo == self.repos[0]:
                return plan
            return plan.model_copy(update={"repo": self.repos[0]})
        if plan.repo and plan.repo not in self.repos:
            return plan.model_copy(update={"repo": None})
        return plan

    def cypher_params(self):
        """
        The selection as parameters for an LLM-written query: $repos ("owner/name") and
        $jira_projects ("<site>/<KEY>"). Both are always there, so a query can name either.
        """
        return {"repos": list(self.repos), "jira_projects": list(self.jira_projects)}

    def describe(self):
        """One line for the logs and for the answer's notes."""
        if self.is_everything:
            return "all sources"
        parts = list(self.repos) + [f"Jira {key}" for key in self.jira_projects]
        return ", ".join(parts)


# --- Does an LLM-written query keep to the scope? ----------------------------------------
# The labels and relationship types a query names, read from its code (strings and comments
# blanked out), decide which sources it reads. app/llm/graph_schema.py lists them all.
REPOSITORY_DATA = frozenset({
    "Repository", "Commit", "PullRequest", "File", "Component",
    "AUTHORED", "MODIFIES", "BELONGS_TO", "PARENT", "OPENED", "REVIEWED", "MERGED_AS",
    "EXPERT_IN", "CONTRIBUTED_TO", "CONTRIBUTES_TO", "OWNS",
})
# People span repositories (and their totals count every one), so inside a project with
# repositories a query about people must keep to them too. A Jira-only project may still
# reach a person's GitHub side through SAME_PERSON_AS.
PEOPLE = frozenset({"Contributor", "User", "Author"})
JIRA_DATA = frozenset({
    "JiraProject", "JiraIssue", "JiraUser", "JiraBoard", "JiraSprint",
    "REPORTED", "ASSIGNED_TO", "CREATED", "CHANGED", "LOGGED", "IN_SPRINT", "ON", "FOR", "PART_OF",
    "SAME_PERSON_AS",
})
# ":Label", ":TYPE", and alternatives such as ":EXPERT_IN|CONTRIBUTED_TO".
_NAMES_RE = re.compile(r":\s*(\w+(?:\s*\|\s*:?\s*\w+)*)")


def _names_in(code):
    return {name.strip(" :") for match in _NAMES_RE.finditer(code) for name in match.group(1).split("|")}


def query_scope_problem(query, scope):
    """
    Why an LLM-written `query` doesn't keep to `scope`, or None when it does (or there is no
    scope). Checked before the query runs, so a query that would read outside the project
    never does.

    A query that reads repository data must filter by $repos, or name one of the project's
    repositories (the LLM sometimes writes the names in, which keeps to them just the same).
    One that reads Jira must filter by $jira_projects, or name one of the project's Jira
    projects, and a project with no Jira projects allows no Jira at all. This checks that the
    filter is there, not that every clause uses it: the writer's instructions cover that.
    """
    if scope is None or scope.is_everything:
        return None
    code = code_without_literals(query)
    names = _names_in(code)
    if scope.repos:
        if names & (REPOSITORY_DATA | PEOPLE) and "$repos" not in code \
                and not any(repo in query for repo in scope.repos):
            return ("The question is limited to the project's repositories, but this query does not "
                    "filter by $repos. Reach every commit, pull request, file, component and person's "
                    "work through its repository and keep it IN $repos.")
    elif names & REPOSITORY_DATA:
        return ("This project has no repositories, so the query must not read commits, pull requests, "
                "files or components.")
    if names & JIRA_DATA:
        if not scope.jira_projects:
            return "This project has no Jira projects, so the query must not match any Jira nodes."
        # Written in as "<site>/<KEY>" or as the key alone, always as the whole string.
        named = {*scope.jira_projects, *(project.rsplit("/", 1)[-1] for project in scope.jira_projects)}
        if "$jira_projects" not in code and not any(f"'{name}'" in query or f'"{name}"' in query for name in named):
            return ("The question is limited to the project's Jira projects, but this query does not "
                    "filter by $jira_projects. Keep every Jira issue to a project whose "
                    "site + '/' + key is IN $jira_projects.")
    return None
