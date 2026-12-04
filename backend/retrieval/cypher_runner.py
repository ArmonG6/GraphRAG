"""Read-only Cypher execution.

Every Cypher query that did not come from our own hand-written code (i.e. anything
an LLM wrote) must go through `run_cypher`. It never raises; failures come back as
`QueryResult(ok=False, error=...)` so the caller (or the LLM) can react.

Defense in layers -- no single layer is trusted on its own:

  1. Static check (`check_read_only`): comments, string literals and backtick
     identifiers are blanked out, then the remaining text is scanned for write /
     admin keywords, procedure calls and multiple statements.
     `WHERE c.message CONTAINS 'delete'` is allowed; `MATCH (n) DELETE n` is not.
  2. Read transaction: the query runs inside `session.execute_read` with
     READ access mode. The Neo4j server rejects writes in a read transaction
     (Neo.ClientError.Statement.AccessMode). Works on Community Edition.
  3. Read-only user (optional): with NEO4J_READONLY_USER / NEO4J_READONLY_PASSWORD
     set, the driver logs in as a user that only has the `reader` role. Requires
     Enterprise Edition or Aura. Community has no roles (every user can write), so
     there the runner uses the normal login and layers 1 and 2 protect the data.
     Setup on Enterprise or Aura (run as admin):

         CREATE USER ci_reader SET PASSWORD 'change-me' CHANGE NOT REQUIRED;
         GRANT ROLE reader TO ci_reader;

Result size and runtime are bounded twice as well: a LIMIT is injected/clamped in
the query text, and the driver never fetches more than `max_rows` records. The
transaction has a server-side timeout.
"""

import logging
import os
import re
from functools import lru_cache
from typing import Any

from neo4j import READ_ACCESS, Driver, GraphDatabase, unit_of_work
from neo4j.exceptions import (
    AuthError,
    ClientError,
    CypherSyntaxError,
    Neo4jError,
    ServiceUnavailable,
    SessionExpired,
)

from retrieval.models import QueryError, QueryErrorKind, QueryResult

log = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 100
DEFAULT_TIMEOUT_S = 10.0

# Clauses that write data or change schema/security. DETACH, FOREACH and LOAD (CSV)
# only appear in writing/importing queries; the rest are admin commands.
FORBIDDEN_KEYWORDS = (
    "CREATE", "DELETE", "DETACH", "SET", "MERGE", "REMOVE", "DROP",
    "FOREACH", "LOAD", "ALTER", "RENAME", "GRANT", "DENY", "REVOKE",
    "TERMINATE", "SHOW", "USE",
)

# Things whose contents must not be scanned for keywords. Order matters: whichever
# token starts first wins, which is exactly how a real tokenizer behaves.
_OPAQUE_TOKEN_RE = re.compile(
    r"""
      '(?:[^'\\]|\\.)*'     # 'single-quoted string'
    | "(?:[^"\\]|\\.)*"     # "double-quoted string"
    | `[^`]*`               # `backtick identifier`
    | //[^\n]*              # line comment
    | /\*.*?\*/             # block comment
    """,
    re.VERBOSE | re.DOTALL,
)
# Keyword as a standalone word, not a property/parameter name (`c.set`, `$merge`).
# `is_merge` and `created_at` never match because `_` is a word character.
_FORBIDDEN_RE = re.compile(
    r"(?<![.$])\b(" + "|".join(FORBIDDEN_KEYWORDS) + r")\b", re.IGNORECASE
)
# `CALL db.labels()` / `CALL apoc.x()` run procedures (some write); `CALL { ... }`
# and `CALL (x) { ... }` are read-safe subqueries and are allowed.
_PROCEDURE_CALL_RE = re.compile(r"\bCALL\s+(?![{(])", re.IGNORECASE)
_RETURN_RE = re.compile(r"\bRETURN\b", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\bLIMIT\s+(\S+)", re.IGNORECASE)


class Neo4jNotConfigured(RuntimeError):
    """Read-only connection settings are missing from the environment."""


def _blank_opaque_tokens(query: str) -> str:
    """Replace strings, comments and backtick identifiers with spaces.

    Length-preserving, so character positions still line up with `query`.
    """
    return _OPAQUE_TOKEN_RE.sub(lambda m: " " * len(m.group()), query)


def code_without_literals(query: str) -> str:
    """The query with its strings, comments and backtick identifiers blanked out, for scanning
    the code itself (retrieval.scope reads the labels a query matches this way)."""
    return _blank_opaque_tokens(query)


def _strip_trailing_semicolon(query: str) -> str:
    query = query.strip()
    if query.endswith(";"):
        query = query[:-1].rstrip()
    return query


def check_read_only(query: str) -> str | None:
    """Return a rejection reason if `query` is not a single read-only statement, else None.

    This is layer 1 only. A None here does NOT make a query safe to run outside
    `run_cypher`.
    """
    query = _strip_trailing_semicolon(query)
    if not query:
        return "Query is empty."

    code = _blank_opaque_tokens(query)
    if ";" in code:
        return "Only a single statement is allowed (found ';')."
    if m := _FORBIDDEN_RE.search(code):
        return f"Query is read-only; '{m.group(1).upper()}' is not allowed."
    if _PROCEDURE_CALL_RE.search(code):
        return "Procedure calls (CALL name(...)) are not allowed; use CALL { ... } subqueries instead."
    return None


def enforce_limit(query: str, max_rows: int) -> str:
    """Make sure the final RETURN of `query` has a LIMIT no larger than `max_rows`.

    - No LIMIT after the last RETURN  -> append `LIMIT max_rows` on a new line
      (a new line so a trailing `// comment` cannot swallow it).
    - Literal LIMIT above `max_rows`  -> clamp it down.
    - LIMIT with a parameter/expression -> leave it; the fetch cap in
      `run_cypher` still applies.
    """
    query = _strip_trailing_semicolon(query)
    code = _blank_opaque_tokens(query)

    returns = list(_RETURN_RE.finditer(code))
    tail_start = returns[-1].start() if returns else 0
    limit = _LIMIT_RE.search(code, tail_start)

    if limit is None:
        return f"{query}\nLIMIT {max_rows}"
    value = limit.group(1)
    if value.isdigit() and int(value) > max_rows:
        start, end = limit.span(1)
        return f"{query[:start]}{max_rows}{query[end:]}"
    return query


@lru_cache(maxsize=1)
def get_readonly_driver() -> Driver:
    """Shared driver for running LLM-written queries (from environment).

    Logs in as the read-only user when NEO4J_READONLY_USER / NEO4J_READONLY_PASSWORD
    are set (layer 3), otherwise with the normal login, NEO4J_USERNAME / NEO4J_PASSWORD.
    Half a read-only login is an error, never a quiet fall back to the normal one.
    """
    if os.environ.get("NEO4J_READONLY_USER") or os.environ.get("NEO4J_READONLY_PASSWORD"):
        user_var, password_var = "NEO4J_READONLY_USER", "NEO4J_READONLY_PASSWORD"
    else:
        user_var, password_var = "NEO4J_USERNAME", "NEO4J_PASSWORD"
    missing = [v for v in ("NEO4J_URI", user_var, password_var) if not os.environ.get(v)]
    if missing:
        raise Neo4jNotConfigured(f"Neo4j connection for queries not configured; missing env vars: {', '.join(missing)}")
    return GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ[user_var], os.environ[password_var]),
        # execute_read retries transient errors; keep that short so a chat request can't hang.
        max_transaction_retry_time=5.0,
    )


def _to_plain(value: Any) -> Any:
    """Convert Neo4j values into JSON-friendly Python values."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {k: _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    if hasattr(value, "iso_format"):  # neo4j.time.Date / DateTime / Time / Duration
        return value.iso_format()
    return str(value)


def _classify_error(exc: Exception) -> QueryErrorKind:
    code = getattr(exc, "code", None) or ""
    if isinstance(exc, (AuthError, ServiceUnavailable, SessionExpired, Neo4jNotConfigured)):
        return "connection"
    if isinstance(exc, CypherSyntaxError):
        return "syntax"
    if "TransactionTimedOut" in code:
        return "timeout"
    if "AccessMode" in code or "Forbidden" in code:
        return "rejected"
    if isinstance(exc, (ClientError, Neo4jError)):
        return "database"
    return "internal"


def _failure(query: str, kind: QueryErrorKind, message: str) -> QueryResult:
    return QueryResult(ok=False, query=query, error=QueryError(kind=kind, message=message))


def run_cypher(
    query: str,
    params: dict[str, Any] | None = None,
    *,
    driver: Driver | None = None,
    database: str | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> QueryResult:
    """Run one read-only Cypher query against Neo4j. Never raises.

    Args:
        query: Cypher text. Must be a single read-only statement.
        params: Query parameters ($name placeholders). Prefer these over string
            formatting for any user-supplied value.
        driver: Neo4j driver to use; defaults to the shared read-only driver.
            Tests pass a fake here.
        database: Neo4j database name; None means the server default.
        max_rows: Hard cap on rows returned.
        timeout_s: Server-side transaction timeout in seconds.
    """
    if reason := check_read_only(query):
        return _failure(query, "rejected", reason)

    final_query = enforce_limit(query, max_rows)

    @unit_of_work(timeout=timeout_s)
    def _work(tx):
        result = tx.run(final_query, params or {})
        columns = list(result.keys())
        # Fetch one extra record only to learn whether we truncated.
        records = result.fetch(max_rows + 1)
        return columns, [_to_plain(r.data()) for r in records]

    try:
        driver = driver or get_readonly_driver()
        with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
            columns, rows = session.execute_read(_work)
    except Exception as exc:  # noqa: BLE001 -- contract is "never raise"
        kind = _classify_error(exc)
        if kind == "internal":
            log.exception("Unexpected error running Cypher")
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        return _failure(final_query, kind, message)

    return QueryResult(
        ok=True,
        query=final_query,
        columns=columns,
        rows=rows[:max_rows],
        truncated=len(rows) > max_rows,
    )
