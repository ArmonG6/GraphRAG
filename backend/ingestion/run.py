# Ingest a GitHub repo into Postgres, then run the LLM summaries, in one command.
#
# Run (from this folder):
#   export PGPASSWORD=postgres
#   export ENRICH_KEY=sk-or-...                                   # not needed with --skip-enrich
#   env -u GITHUB_TOKEN python run.py --repo owner/name --sample   # quick check: newest 5 commits
#   env -u GITHUB_TOKEN python run.py --repo owner/name            # full run
#   env -u GITHUB_TOKEN python run.py --repo owner/name --skip-enrich
#
# Both steps are safe to re-run (see ingest.py and enrich.py), so after a --sample run
# you can run again without --sample and only the missing work is done.

import argparse

import ingest

SAMPLE_SIZE = 5


def parse_args():
    ap = argparse.ArgumentParser(description="Ingest a GitHub repo into Postgres, then summarize commits with an LLM.")
    ap.add_argument("--repo", help="owner/name, e.g. presmihaylov/todocheck (default: OWNER/REPO in ingest.py)")
    ap.add_argument("--since", help="only commits after this date, YYYY-MM-DD")
    ap.add_argument("--skip-enrich", action="store_true", help="only ingest; do not call the LLM")
    ap.add_argument("--sample", action="store_true", help=f"only the newest {SAMPLE_SIZE} commits, to check everything works")
    return ap.parse_args()


def main():
    args = parse_args()
    limit = SAMPLE_SIZE if args.sample else None

    ingest.run(args.repo, args.since, limit)

    if args.skip_enrich:
        print("Skipping LLM enrichment (--skip-enrich)")
        return

    import enrich  # imported here so --skip-enrich works without the LLM packages installed

    enrich.run(limit)


if __name__ == "__main__":
    main()
