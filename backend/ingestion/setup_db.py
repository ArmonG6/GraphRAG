#!/usr/bin/env python3
"""
Create the rag_db tables for one source, or both.

  github  schema.sql           GitHub tables in public. Drops and recreates them (wipes GitHub data).
  jira    jira_schema.sql      Jira tables in the jira schema. Drops and recreates them (wipes Jira data).
  both    all of the above, plus jira_github_join.sql (views joining the two).

Source is set with --source, or INGEST_SOURCE in backend/.env or the terminal (--source wins).
Default: both.

Usage (from this folder):
  python setup_db.py --source jira
  python setup_db.py --source github --yes
"""

import argparse
import os
import sys
from pathlib import Path

import psycopg2

try:                     # imported as ingestion.setup_db (tests)
    from .ingest import DB, load_settings
except ImportError:      # run as a script from this folder
    from ingest import DB, load_settings

HERE = Path(__file__).resolve().parent
SOURCES = ("github", "jira", "both")

FILES = {
    "github": ["sources.sql", "app_users.sql", "schema.sql", "projects.sql"],
    "jira": ["sources.sql", "app_users.sql", "jira_schema.sql"],
    # projects.sql references public.users and public.repositories, so it needs the GitHub
    # schema; the resolved-board view needs the Jira one, and lives in the join file.
    "both": ["sources.sql", "app_users.sql", "schema.sql", "jira_schema.sql", "projects.sql", "jira_github_join.sql"],
}


def connect():
    dsn = os.environ.get("PG_DSN")
    return psycopg2.connect(dsn) if dsn else psycopg2.connect(**DB)


def parse_args():
    ap = argparse.ArgumentParser(description="Create the rag_db tables for GitHub, Jira, or both.")
    ap.add_argument("--source", choices=SOURCES, help="github | jira | both (default: INGEST_SOURCE, else both)")
    ap.add_argument("--yes", action="store_true", help="do not ask before dropping existing tables")
    return ap.parse_args()


def main():
    load_settings()
    args = parse_args()
    source = (args.source or os.environ.get("INGEST_SOURCE") or "both").lower()
    if source not in SOURCES:
        sys.exit(f"INGEST_SOURCE must be one of {', '.join(SOURCES)}, not {source!r}")

    files = FILES[source]
    wipes = [f for f in files if f in ("schema.sql", "jira_schema.sql")]
    listed = ", ".join(files)
    print(f"Source: {source}  files: {listed}")
    print("These files drop their existing tables first: " + ", ".join(wipes))
    print("sources.sql and projects.sql only add what is missing, so the source registry")
    print("and the projects (with their repositories and boards) survive a reload.")
    if not args.yes:
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("Cancelled.")

    conn = connect()
    try:
        for name in files:
            sql_text = (HERE / name).read_text(encoding="utf-8")
            with conn.cursor() as cur:
                cur.execute(sql_text)
            conn.commit()
            print(f"Applied {name}")
    finally:
        conn.close()
    print("Done")


if __name__ == "__main__":
    main()
