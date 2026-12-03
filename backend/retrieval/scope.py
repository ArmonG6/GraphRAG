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

What is not
  - person profiles and activity counts: the graph stores them per person across every
    repository, so narrowing them to a repository would need those counts recomputed.
"""

from dataclasses import dataclass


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
