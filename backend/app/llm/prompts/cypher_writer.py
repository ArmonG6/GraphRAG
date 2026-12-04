"""Write a read-only Cypher query for a question the fixed lookups can't answer.

Structure: system rules with the graph schema (app/llm/graph_schema.py), then example
questions with their queries as earlier chat turns, then the question with today's date.
On a retry, the failed query and its error follow as one more exchange, so the LLM can fix it.

The examples use generic values (Ada, cache) so the LLM learns the patterns, not facts
about the real repository, and they avoid the questions we check the route with. They must
pass the read-only check, and they run on the real graph in tests/test_cypher_writer.py.
"""

import logging
from collections.abc import Sequence
from datetime import date

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.llm.graph_schema import GRAPH_SCHEMA
from app.llm.llm_provider import raise_if_unavailable
from retrieval.models import QueryResult

log = logging.getLogger(__name__)


class CypherQuery(BaseModel):
    """One read-only Cypher query that answers the question."""

    query: str = Field(description="A single read-only Cypher statement, or an empty string if the graph can't answer.")


SYSTEM_PROMPT = f"""\
You write one read-only Cypher query for Neo4j that answers a question about a software \
repository's contributors and code. The graph is described below.

Rules:
- Write a single read-only statement: MATCH, OPTIONAL MATCH, WITH, WHERE, UNWIND, RETURN, \
ORDER BY, LIMIT and CALL {{ ... }} subqueries. Never write CREATE, MERGE, SET, DELETE or \
REMOVE, and never call procedures.
- Use only the labels, relationships and properties listed below.
- Return a small table that answers the question directly. Name every column with AS, \
e.g. AS person or AS reviews, put the most relevant rows first, and return at most 25 rows.
- Show people by name, components by name and pull requests by number and title.
- Leave out bots unless the question is about them.
- Apply any time limit in the question to the dates in the graph. For a time relative to \
now, such as "last year", use datetime() - duration(...), not a written-out date.
- When you are told which person or component the question means, match it by the ID \
given (contributor_id or component_key), not by name.
- People name files loosely ("the README", "auth.go"). Match a file by the end of its \
path, ignoring case, e.g. toLower(f.path) ENDS WITH 'auth.go', or for a name without an \
extension, any file of that name: toLower(f.path) =~ '(.*/)?readme([.].*)?'.
- If this graph can't answer the question, return an empty query instead of guessing.

Graph:
{GRAPH_SCHEMA}"""

EXAMPLES: list[tuple[str, str]] = [
    (
        "Which components have no expert?",
        "MATCH (c:Component)\n"
        "WHERE NOT ()-[:EXPERT_IN]->(c)\n"
        "RETURN c.name AS component\n"
        "ORDER BY component",
    ),
    (
        "Who approved the most pull requests in the last year?",
        "MATCH (p:Contributor)-[r:REVIEWED]->(pr:PullRequest)\n"
        "WHERE r.state = 'APPROVED' AND r.submitted_at >= datetime() - duration({years: 1})\n"
        "  AND NOT (p)-[:OPENED]->(pr) AND NOT coalesce(p.is_bot, false)\n"
        "RETURN coalesce(p.name, p.login) AS person, count(DISTINCT pr) AS approved_prs\n"
        "ORDER BY approved_prs DESC\n"
        "LIMIT 10",
    ),
    (
        "Who else works on the components Sam works on?\n\n"
        "(\"Sam\" in the question is Sam Lee: match them by contributor_id 'github:1001'.)",
        "MATCH (sam:Contributor {contributor_id: 'github:1001'})-[:CONTRIBUTED_TO]->(c:Component)"
        "<-[w:CONTRIBUTED_TO]-(p:Contributor)\n"
        "WHERE p <> sam AND NOT coalesce(p.is_bot, false)\n"
        "RETURN coalesce(p.name, p.login) AS person, count(DISTINCT c) AS shared_components,\n"
        "       collect(DISTINCT c.name) AS components\n"
        "ORDER BY shared_components DESC\n"
        "LIMIT 10",
    ),
    (
        "How many bug fixes did Ada make in the cache component each year?",
        "MATCH (p:Contributor)-[:AUTHORED]->(c:Commit)-[:MODIFIES]->(:File)-[:BELONGS_TO]->(k:Component {name: 'cache'})\n"
        "WHERE (toLower(p.name) CONTAINS 'ada' OR toLower(p.login) CONTAINS 'ada') AND c.llm_category = 'bugfix'\n"
        "RETURN c.committed_at.year AS year, count(DISTINCT c) AS bug_fixes\n"
        "ORDER BY year",
    ),
    (
        "What got done in sprint 7, and by whom?",
        "MATCH (i:JiraIssue)-[:IN_SPRINT]->(s:JiraSprint)\n"
        "WHERE toLower(s.name) CONTAINS 'sprint 7'\n"
        "OPTIONAL MATCH (u:JiraUser)-[:ASSIGNED_TO]->(i)\n"
        "RETURN coalesce(u.display_name, 'unassigned') AS assignee, i.key AS issue, i.summary AS summary,\n"
        "       i.status AS status\n"
        "ORDER BY assignee, issue\n"
        "LIMIT 25",
    ),
]


def _example_messages() -> list[BaseMessage]:
    messages: list[BaseMessage] = []
    for question, query in EXAMPLES:
        messages.append(HumanMessage(content=question))
        messages.append(AIMessage(content=CypherQuery(query=query).model_dump_json()))
    return messages


def scope_lines(scope) -> list[str]:
    """
    What the writer is told when the question is limited to a project or a selection of
    sources (retrieval.scope.Scope). The query receives them as $repos and $jira_projects.
    """
    if scope is None or scope.is_everything:
        return []
    lines = ["Answer only from the sources this question is about. They are given to the query as "
             "parameters: write $repos and $jira_projects themselves in the query, never the names."]
    if scope.repos:
        lines.append(
            f"$repos holds the repositories {', '.join(scope.repos)}. Match only commits, pull requests, "
            "files, components, repositories and people's work in these, each reached through its "
            "repository, e.g. (c:Commit)-[:IN]->(r:Repository) WHERE r.full_name IN $repos, or for a "
            "component k.repo IN $repos. Count a person's work through those, never with the Contributor "
            "totals (commit_count, pr_count, review_count, first_active, last_active), which cover every "
            "repository."
        )
    else:
        lines.append("$repos is empty: match no commits, pull requests, files, components or repositories.")
    if scope.jira_projects:
        lines.append(
            f"$jira_projects holds the Jira projects {', '.join(scope.jira_projects)} (site/KEY). Match only "
            "Jira issues of these, e.g. (i:JiraIssue)-[:IN]->(jp:JiraProject) "
            "WHERE jp.site + '/' + jp.key IN $jira_projects."
        )
    else:
        lines.append("$jira_projects is empty: match no Jira nodes.")
    return lines


def build_messages(question: str, *, today: date, repo: str | None = None, names: Sequence[str] = (),
                   failed: QueryResult | None = None, scope=None) -> list[BaseMessage]:
    """The prompt: rules and schema, the examples, the question, and a failed attempt if there was one.

    `names` says which people and components the question means, with their IDs in the graph.
    `scope` limits the question to a project's sources (scope_lines); without one, the
    classifier's `repo` guess is passed on as a hint.
    """
    about = [f"Today is {today.isoformat()}."]
    limits = scope_lines(scope)
    if repo and not limits:
        about.append(f"The question is about the repository {repo}.")
    about.extend(names)
    about.extend(limits)
    messages = [SystemMessage(content=SYSTEM_PROMPT), *_example_messages(),
                HumanMessage(content=f"{question}\n\n(" + "\n".join(about) + ")")]
    if failed is not None and failed.error is not None:
        messages.append(AIMessage(content=CypherQuery(query=failed.query).model_dump_json()))
        messages.append(HumanMessage(content=(
            f"That query failed ({failed.error.kind}): {failed.error.message}\n"
            "Write a corrected query for the same question."
        )))
    return messages


def write_cypher(question: str, llm: BaseChatModel, *, today: date, repo: str | None = None,
                 names: Sequence[str] = (), failed: QueryResult | None = None, scope=None) -> str | None:
    """The LLM's query for `question`, or None if it wrote none.

    `failed` is the previous attempt, to have the LLM fix it. `scope` limits the question to a
    project's sources. An answer that cannot be read, or an empty query, returns None, so the
    caller can stop instead of running nothing. A call that fails outright raises ModelUnavailable.
    """
    messages = build_messages(question, today=today, repo=repo, names=names, failed=failed, scope=scope)
    try:
        result = llm.with_structured_output(CypherQuery).invoke(messages)
    except Exception as error:  # noqa: BLE001 -- an unreadable answer means no query
        raise_if_unavailable(error)
        log.warning("Writing a Cypher query failed for %r", question, exc_info=True)
        return None
    return result.query.strip() or None
