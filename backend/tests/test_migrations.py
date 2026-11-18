"""The migrations must give an existing database the same columns schema.sql gives a new one.

schema.sql drops every table, so a database that already holds data gets new columns from
ingestion/migrations/ instead. If the two disagree, a teammate who migrated ends up with a
different table from one who started fresh.
"""

import re
from pathlib import Path

import pytest

INGESTION = Path(__file__).resolve().parents[1] / "ingestion"
SCHEMA = (INGESTION / "schema.sql").read_text(encoding="utf-8")
MIGRATIONS = sorted((INGESTION / "migrations").glob("*.sql"))

ADD_COLUMN = re.compile(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)\s+([^;]+);")


def _without_comments(sql: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


def _schema_column_type(table: str, column: str) -> str | None:
    """The type schema.sql's CREATE TABLE gives a column, or None if the table or column isn't there."""
    match = re.search(rf"^CREATE TABLE {table} \((.*?)^\);", _without_comments(SCHEMA), re.M | re.S)
    if not match:
        return None
    for line in match.group(1).splitlines():
        words = line.strip().rstrip(",").split(None, 1)
        if len(words) == 2 and words[0] == column:
            return words[1]
    return None


def _added_columns() -> list[tuple[str, str, str, str]]:
    found = []
    for path in MIGRATIONS:
        for table, column, sql_type in ADD_COLUMN.findall(_without_comments(path.read_text(encoding="utf-8"))):
            found.append((path.name, table, column, " ".join(sql_type.split())))
    return found


def test_the_migrations_add_the_pull_request_embedding_columns():
    added = {(table, column) for _, table, column, _ in _added_columns()}
    assert {("pull_requests", "embedding"), ("pull_requests", "embedding_model")} <= added


@pytest.mark.parametrize(("migration", "table", "column", "sql_type"), _added_columns())
def test_schema_sql_has_every_column_a_migration_adds(migration, table, column, sql_type):
    assert _schema_column_type(table, column) == sql_type, f"{migration} adds {table}.{column} {sql_type}"


@pytest.mark.parametrize("path", MIGRATIONS, ids=lambda p: p.name)
def test_migrations_never_drop_anything_and_are_safe_to_rerun(path):
    sql = _without_comments(path.read_text(encoding="utf-8")).upper()
    assert "DROP" not in sql
    assert sql.count("ADD COLUMN") == sql.count("ADD COLUMN IF NOT EXISTS")
