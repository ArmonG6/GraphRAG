"""Pydantic return models for the retrieval layer.

These models are the contract between retrieval, the LLM layer, and the API.
Change them deliberately and tell the team.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

QueryErrorKind = Literal[
    "rejected",    # blocked before or by the database: write keyword, procedure call, read-only violation
    "syntax",      # Neo4j could not parse the query
    "timeout",     # query exceeded the transaction timeout
    "connection",  # Neo4j unreachable, bad credentials, or driver not configured
    "database",    # any other Neo4j error (unknown label/property type errors, etc.)
    "internal",    # unexpected bug in our code; details are logged
]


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
