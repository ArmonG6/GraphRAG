# Ingest GitHub repositories and Jira projects into Postgres, then run the LLM
# summaries for the commits, in one command.
#
# Settings (PG_DSN, the OpenRouter key, GITHUB_TOKEN and the JIRA_* site settings) come
# from backend/.env or your terminal; the terminal wins. With backend/.env filled in,
# the exports below aren't needed.
#
# Run (from this folder):
#   export PGPASSWORD=postgres
#   export ENRICH_KEY=sk-or-...                                   # not needed with --skip-enrich
#   python run.py --repo owner/name --sample                       # quick check: newest 5 commits
#   python run.py --repo owner/name --repo other/name              # several repositories
#   python run.py --repo owner/name --project acme/SCRUM --project oss/ENG
#   python run.py --all --skip-enrich                              # every selected source
#
# Both steps are safe to re-run (see ingest.py, jira_ingest.py and enrich.py), so after a
# --sample run you can run again without --sample and only the missing work is done.
#
# Every repository and Jira project that is ingested is registered in public.sources
# (sources.sql), which is the list the app shows and answers from.

import argparse
import os

import ingest
import jira_ingest
import sources

SAMPLE_SIZE = 5


def parse_args():
    ap = argparse.ArgumentParser(
        description="Ingest GitHub repositories and Jira projects into Postgres, then "
                    "summarize commits with an LLM."
    )
    ap.add_argument("--source", choices=("github", "jira", "both"),
                    help="github | jira | both (default: INGEST_SOURCE, else both). "
                         "Create tables with setup_db.py")
    ap.add_argument("--repo", action="append", metavar="OWNER/NAME",
                    help="GitHub repository; repeat for more. Default: OWNER/REPO in ingest.py")
    ap.add_argument("--project", action="append", metavar="[SITE/]PROJECT",
                    help="Jira project; <site> picks the Jira site when several are configured. "
                         "Repeat for more")
    ap.add_argument("--all", action="store_true",
                    help="every selected source in public.sources, or every project the Jira "
                         "sites list when no Jira project has been ingested yet")
    ap.add_argument("--since", help="only commits, pull requests and issues after this date, YYYY-MM-DD")
    ap.add_argument("--skip-prs", action="store_true", help="do not ingest pull requests, reviews and comments")
    ap.add_argument("--skip-enrich", action="store_true", help="only ingest; do not call the LLM")
    ap.add_argument("--sample", action="store_true",
                    help=f"only the newest {SAMPLE_SIZE} commits and {SAMPLE_SIZE} PRs, and "
                         f"{SAMPLE_SIZE} issues per project, to check everything works")
    return ap.parse_args()


def selected_sources():
    """The (repos, jira targets) marked selected in public.sources."""
    conn = ingest.connect()
    try:
        if sources.ensure_schema(conn):
            print("Created public.sources (sources.sql)")
        with conn.cursor() as cur:
            rows = sources.list_sources(cur, selected=True)
    finally:
        conn.close()

    repos = [row["external_id"] for row in rows if row["kind"] == sources.GITHUB]
    # A Jira source stores the site as a host, which is also a valid way to name it.
    projects = [row["external_id"] for row in rows if row["kind"] == sources.JIRA]
    return repos, projects


def main():
    ingest.load_settings()
    args = parse_args()
    source = (args.source or os.environ.get("INGEST_SOURCE") or "both").lower()
    limit = SAMPLE_SIZE if args.sample else None

    repos = list(args.repo or [])
    projects = list(args.project or [])
    if args.all and not (repos or projects):
        repos, projects = selected_sources()
        if not repos and not projects:
            raise SystemExit("Nothing is selected in public.sources yet; name a --repo or --project.")

    failures = []

    if source in ("github", "both") and repos:
        for repo in repos:
            try:
                ingest.run(repo, args.since, limit, args.skip_prs)
            except SystemExit as error:  # a rate limit stops one repository, not the run
                failures.append(f"{repo}: {error}")
                print(error)

        if args.skip_enrich:
            print("Skipping LLM enrichment (--skip-enrich)")
        else:
            import enrich  # imported here so --skip-enrich works without the LLM packages

            enrich.run(limit)
    elif source in ("github", "both") and not repos:
        print("No GitHub repositories named; skipping GitHub ingestion.")

    if source in ("jira", "both") and projects:
        sites = sources.jira_sites_from_env()
        try:
            targets = sources.jira_targets(projects, sites)
        except sources.SourceConfigError as error:
            raise SystemExit(str(error))
        totals, jira_failures = jira_ingest.run(
            targets, since=args.since, limit=limit, to_db=True,
        )
        failures.extend(jira_failures)
        print(f"{totals['issues']} Jira issues stored")
    elif source in ("jira", "both") and not projects:
        print("No Jira projects named; skipping Jira ingestion "
              "(set JIRA_<SITE>_PROJECTS or pass --project).")

    if failures:
        raise SystemExit("Some sources failed:\n  " + "\n  ".join(failures))
    print("Done")


if __name__ == "__main__":
    main()
