# Ingest a GitHub repo into Postgres, then run the LLM summaries, in one command.
#
# Settings (PG_DSN, the OpenRouter key, GITHUB_TOKEN) come from backend/.env or your
# terminal; the terminal wins. With backend/.env filled in, the exports below aren't needed.
#
# Run (from this folder):
#   export PGPASSWORD=postgres
#   export ENRICH_KEY=sk-or-...                                   # not needed with --skip-enrich
#   env -u GITHUB_TOKEN python run.py --repo owner/name --sample   # quick check: newest 5 commits
#   env -u GITHUB_TOKEN python run.py --repo owner/name            # full run
#   env -u GITHUB_TOKEN python run.py --repo owner/name --skip-enrich
#   env -u GITHUB_TOKEN python run.py --repo owner/name --skip-prs     # commits only
#
# Both steps are safe to re-run (see ingest.py and enrich.py), so after a --sample run
# you can run again without --sample and only the missing work is done.

import argparse
import os

import ingest

SAMPLE_SIZE = 5


def parse_args():
    ap = argparse.ArgumentParser(description="Ingest a GitHub repo into Postgres, then summarize commits with an LLM.")
    ap.add_argument("--source", choices=("github", "jira", "both"),
                     help="github | jira | both (default: INGEST_SOURCE, else both). Create tables with setup_db.py")
    ap.add_argument("--repo", help="owner/name, e.g. presmihaylov/todocheck (default: OWNER/REPO in ingest.py)")
    ap.add_argument("--since", help="only commits and PRs after this date, YYYY-MM-DD")
    ap.add_argument("--skip-prs", action="store_true", help="do not ingest pull requests, reviews and comments")
    ap.add_argument("--skip-enrich", action="store_true", help="only ingest; do not call the LLM")
    ap.add_argument("--sample", action="store_true", help=f"only the newest {SAMPLE_SIZE} commits and {SAMPLE_SIZE} PRs, to check everything works")
    return ap.parse_args()


def main():
    ingest.load_settings()
    args = parse_args()
    source = (args.source or os.environ.get("INGEST_SOURCE") or "both").lower()
    if source == "jira":
        print("Source is jira: skipping GitHub ingestion. Jira loading is not implemented yet.")
        return
    if source == "both":
        print("Note: Jira loading is not implemented yet; only GitHub is ingested.")

    limit = SAMPLE_SIZE if args.sample else None

    ingest.run(args.repo, args.since, limit, args.skip_prs)

    if args.skip_enrich:
        print("Skipping LLM enrichment (--skip-enrich)")
        return

    import enrich  # imported here so --skip-enrich works without the LLM packages installed

    enrich.run(limit)


if __name__ == "__main__":
    main()
