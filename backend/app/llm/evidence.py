"""The evidence pack: every lookup made for one question, so each citation can be traced to it.

Each retrieval call the pipeline makes (the tools in agent_tools.py) is recorded as a
ToolCall: the tool's name, why it was made, its inputs, how many results it returned, how
long it took, any error, and the IDs it returned (commit SHAs, contributor IDs, component
keys, ...). POST /chat returns the calls as `evidence`, with a check that every fact the
answer cites was returned by one of them, the classifier's reason for how it looked the
question up, and the answer's "Why these people" note.

The reasons cost no extra LLM call: the classifier writes its reason with its decision,
the answer step writes the note, and each lookup's reason is written by the code that
decides to make it.

Nothing secret is recorded: inputs come from the question, and errors that could carry
connection details (Neo4j unreachable, bad login, a bug in our code) are replaced with a
plain sentence. The full error is still in the server log.
"""

import time
from collections.abc import Callable, Iterable
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field

from app.llm.context_assembly import Citation
from app.llm.llm_output_schemas import PersonReason
from retrieval.models import QueryResult

T = TypeVar("T")

Route = Literal["topical", "structural", "query", "unsupported"]

# Errors safe to show as they are: they describe the query, not the connection.
_SAFE_ERROR_KINDS = ("rejected", "syntax", "timeout", "database", "scope")
_HIDDEN_ERRORS = {
    "connection": "the graph database couldn't be reached",
    "internal": "an unexpected error (details are in the server log)",
}

# Fields of the retrieval models that hold the IDs citations point to.
_ID_FIELDS = ("sha", "pr_key", "contributor_id", "component_key", "issue_key", "account_id")
_ID_LIST_FIELDS = ("file_keys", "component_keys", "commit_shas")

EMPTY_REASONS: dict[Route, str] = {
    "unsupported": "The question isn't about this repository's contributors or code, so nothing was looked up.",
    "query": "No query could be written for this question, so nothing was looked up.",
}


class ToolCall(BaseModel):
    """One retrieval call made for the question."""

    tool: str = Field(description="The tool's name in agent_tools.py, e.g. search_commits_by_topic.")
    reason: str = Field(description="Why it was made, in one short sentence.")
    step: str = Field(description="The pipeline step that made it, e.g. retrieve_topical (as in the live progress).")
    inputs: dict[str, Any] = Field(default_factory=dict, description="The arguments it was called with.")
    result_count: int = Field(ge=0, description="How many results came back.")
    returned_ids: list[str] = Field(
        default_factory=list,
        description='IDs of everything returned, as citations name them; query rows are "row 1", "row 2", ...',
    )
    duration_ms: int = Field(ge=0)
    error: str | None = Field(default=None, description="Why the call failed, if it did.")


class Evidence(BaseModel):
    """Every lookup made for one question, in the order they were made."""

    route: Route = Field(description="How the question was looked up: by topic, by name, with a written query, or not at all.")
    route_reason: str | None = Field(default=None, description="The classifier's one-sentence reason for the route.")
    tool_calls: list[ToolCall] = Field(default_factory=list)
    empty_reason: str | None = Field(default=None, description="Why nothing was looked up, when tool_calls is empty.")
    untraced: list[str] = Field(
        default_factory=list,
        description="Tags the answer cites that no lookup returned. Empty when every citation traces to a call.",
    )
    people: list[PersonReason] = Field(
        default_factory=list,
        description="The answer's \"Why these people\" note: each person it names, tied to cited facts.",
    )


# --- Recording ---------------------------------------------------------------------------

def returned_ids(result: Any) -> list[str]:
    """The IDs in a retrieval result that a citation can point to, in order, without repeats."""
    if isinstance(result, QueryResult):
        return [f"row {i}" for i in range(1, len(result.rows) + 1)]
    found: dict[str, None] = {}  # dict as an ordered set

    def walk(value: Any) -> None:
        if isinstance(value, BaseModel):
            for name in type(value).model_fields:
                item = getattr(value, name)
                if name in _ID_FIELDS and isinstance(item, str):
                    found.setdefault(item)
                elif name in _ID_LIST_FIELDS:
                    for key in item:
                        found.setdefault(key)
                else:
                    walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(result)
    return list(found)


def result_count(result: Any) -> int:
    if result is None:
        return 0
    if isinstance(result, QueryResult):
        return len(result.rows)
    if isinstance(result, (list, tuple)):
        return len(result)
    return 1  # one object, e.g. a contributor profile


def error_text(result: Any) -> str | None:
    """A failed query's error, safe to show: connection details never leave the server."""
    if not isinstance(result, QueryResult) or result.error is None:
        return None
    kind = result.error.kind
    if kind in _SAFE_ERROR_KINDS:
        return f"{kind}: {result.error.message}"
    return f"{kind}: {_HIDDEN_ERRORS.get(kind, 'the query failed')}"


class ToolCallLog:
    """Records the retrieval calls one pipeline step makes.

        calls = ToolCallLog("retrieve_topical")
        hits = calls.run("search_commits_by_topic", vector_search.search_commits_by_topic,
                         reason='Find commits whose summaries are about "caching".', topic="caching")

    A call that raises is not recorded: the exception ends the question, as it did before.
    """

    def __init__(self, step: str):
        self.step = step
        self.calls: list[ToolCall] = []

    def run(self, tool: str, fn: Callable[..., T], /, *, reason: str, **inputs: Any) -> T:
        """Call `fn(**inputs)`, record the call with `reason`, and return its result."""
        start = time.perf_counter()
        result = fn(**inputs)
        self.calls.append(ToolCall(
            tool=tool,
            reason=reason,
            step=self.step,
            inputs={name: value for name, value in inputs.items() if value is not None},
            result_count=result_count(result),
            returned_ids=returned_ids(result),
            duration_ms=round((time.perf_counter() - start) * 1000),
            error=error_text(result),
        ))
        return result


# --- The pack ------------------------------------------------------------------------------

def _citation_id(citation: Citation) -> str:
    return f"row {citation.ref_id}" if citation.kind == "row" else citation.ref_id


def untraced_citations(citations: Iterable[Citation], tool_calls: Iterable[ToolCall]) -> list[str]:
    """Labels of the cited facts that none of the calls returned."""
    returned = {id_ for call in tool_calls for id_ in call.returned_ids}
    return [c.label for c in citations if _citation_id(c) not in returned]


def build_evidence(route: Route, tool_calls: list[ToolCall], citations: Iterable[Citation], *,
                   route_reason: str | None = None, people: Iterable[PersonReason] = ()) -> Evidence:
    """The evidence pack for one answered (or refused) question."""
    return Evidence(
        route=route,
        route_reason=route_reason,
        tool_calls=tool_calls,
        empty_reason=None if tool_calls else EMPTY_REASONS.get(route, "Nothing was looked up."),
        untraced=untraced_citations(citations, tool_calls),
        people=list(people),
    )
