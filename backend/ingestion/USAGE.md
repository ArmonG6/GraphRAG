# Data ingestion

Loads a GitHub repository's commits, files and pull requests into Postgres (`rag_db`), then uses an
LLM to summarize each commit. Jira can be exported separately to NDJSON. The Postgres data is later
loaded into Neo4j.

Commands assume a fresh Codespace. Run them from the repository root unless a section says otherwise.

| File | What it does |
|------|--------------|
| `run.py` | Runs `ingest.py` then `enrich.py` in one command. This is the usual entry point. |
| `schema.sql` | Creates the tables. **Drops existing tables first**, so running it wipes the data. |
| `ingest.py` | Pulls commits, parents, files and patches (PyDriller) plus users, contributors, commit-to-account links and pull requests with their commits, reviews and comments (GitHub API). Also matches commits with no linked GitHub account to the right person by author name. |
| `enrich.py` | Fills `commits.llm_data` with an LLM summary, task, category, priority and skills for every commit where it is still NULL. |
| `embed_commits.py` | Embeds each commit's LLM summary for topic search and stores it in `commits.embedding`. Commits without a summary wait for `enrich.py`. Run from `backend/`: `python -m ingestion.embed_commits` (`--dry-run` shows the plan at no cost). |
| `sync_github_graph.py` | The graph loader: copies users, repositories, commits, files and pull requests (with their reviews and comments) from Postgres into Neo4j. Safe to re-run. Run from `backend/`: `python ingestion/sync_github_graph.py` (`--dry-run` shows the counts, `--only` runs some steps, `--wipe` deletes everything in Neo4j first, expertise included). |
| `seed_data.sql` | Demo data for testing the graph loader, on ids from 9,000,001 so it can't collide with real data. Run it after `schema.sql`. |
| `neo4j_setup.py` | Creates and checks the Neo4j vector index on the commit embeddings, after the graph is loaded. Run from `backend/`: `python -m ingestion.neo4j_setup`. |
| `expertise.py` | Scores who knows each component (top-level folder, or "(root)") from commits and reviews of other people's pull requests, and writes the components, scores and authors without a GitHub account into Neo4j. Run from `backend/` after the graph loader: `python -m ingestion.expertise` (`--report` prints the scores, `--dry-run` shows what would be written). |
| `jira_schema.sql` | Creates the Jira tables in the `jira` schema. **Drops the Jira tables first**; the GitHub tables in `public` are untouched. |
| `jira_ingest.py` | Loads Jira issues, comments, changelog and worklogs into the `jira` schema, or exports them to NDJSON with `--export-only`. Needs `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`. |
| `setup_db.py` | Creates the tables for one source or both: `--source github`, `jira` or `both`. See [Sources: GitHub, Jira, or both](#sources-github-jira-or-both). |
| `migrations/` | Changes for databases that already hold data. `001_add_commit_embeddings.sql` adds the embedding columns without dropping anything. |

## First run in a Codespace

```bash
# Python packages
test -d backend/.venv || python -m venv backend/.venv
source backend/.venv/bin/activate
pip install -r backend/requirements.txt

# Postgres on port 5433, matching backend/.env.example
docker start rag_db >/dev/null 2>&1 || docker run -d --name rag_db \
  -e POSTGRES_PASSWORD=postgres -p 5433:5432 \
  -v rag_db_data:/var/lib/postgresql/data postgres:16
for _ in {1..30}; do docker exec rag_db pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
docker exec rag_db psql -U postgres -tc "SELECT 1 FROM pg_database WHERE datname = 'rag_db'" \
  | grep -q 1 || docker exec rag_db psql -U postgres -c "CREATE DATABASE rag_db;"

# Tables and settings
docker cp backend/ingestion/schema.sql rag_db:/schema.sql
docker exec rag_db psql -U postgres -d rag_db -f /schema.sql
[ -f backend/.env ] || cp backend/.env.example backend/.env

# Smoke test: newest 5 commits and 5 PRs, no LLM calls
cd backend/ingestion
env -u GITHUB_TOKEN python run.py --repo presmihaylov/todocheck --sample --skip-enrich
```

- `schema.sql` drops and recreates every table, so only run this block on a new database.
- On a new database, the `NOTICE ... does not exist, skipping` lines are normal.
- `env -u GITHUB_TOKEN` ignores the Codespace's built-in token. Without a token in
  `backend/.env`, the smoke test stays within GitHub's 60 requests/hour.
- To use the default repo (`presmihaylov/todocheck`), omit `--repo`.

After closing and reopening the Codespace, from the repository root:

```bash
docker start rag_db
source backend/.venv/bin/activate
cd backend/ingestion
```

If the container was removed, rerun the `docker run` and readiness lines from the quick start, but
not `schema.sql` unless you want a clean database. `backend/.env` is git-ignored; never commit real
keys.

## Full run

Put these in `backend/.env` (from `backend/ingestion`, that is `../.env`) first:

| Setting | Value |
|---------|-------|
| `OPENROUTER_API_KEY` | OpenRouter key (`sk-or-...`). `ENRICH_KEY` wins if both are set. |
| `GITHUB_TOKEN` | Personal access token. PRs cost about 4 requests each, so a full repo needs one. |
| `LLM_MODEL` | Optional OpenRouter model slug; default `anthropic/claude-haiku-5.5`. |
| `PG_DSN` | Already matches the Docker Postgres (`localhost:5433/rag_db`). |

Then, from `backend/ingestion`:

```bash
env -u GITHUB_TOKEN python run.py --repo owner/name
```

`env -u` lets the token in `backend/.env` be used instead of the Codespace's. If you exported your
own `GITHUB_TOKEN` in the terminal, omit `env -u GITHUB_TOKEN`; terminal settings win over `.env`.

| Option | Meaning |
|--------|---------|
| `--repo owner/name` | Repository to ingest (default: `presmihaylov/todocheck`). |
| `--since YYYY-MM-DD` | Only commits and PRs after this date (PRs by creation date). |
| `--skip-prs` | Skip pull requests, reviews and comments. |
| `--skip-enrich` | Ingest only; do not call the LLM. |
| `--sample` | Only the newest 5 commits and 5 PRs. |

Always run `--sample` first; a full run afterwards only does the missing work. Without a GitHub
token, use `--skip-prs` for a full repo because 60 requests/hour is not enough for many PRs. If the
rate limit runs out, the run stops, keeps what it stored, and a re-run continues.

The two steps can also run alone:

```bash
env -u GITHUB_TOKEN python ingest.py --repo owner/name [--since YYYY-MM-DD] [--skip-prs]
python enrich.py [--limit 5]
```

Re-running is safe: inserts are upserts and `llm_data` is never overwritten. At the end of
ingestion, commits whose email is not linked to a GitHub account borrow the account of commits with
the same author name, but only when that name maps to exactly one account.

**Switching to another repository:** reload `schema.sql` first, or the two repos will mix.

## LLM summaries

`enrich.py` processes every commit where `llm_data IS NULL`. Each result is saved on its own, so it
is safe to stop and restart. A commit that still fails after 3 attempts is skipped and counted as
failed; a re-run retries it.

The stored JSON contains `summary`, `task`, `category`, `priority` and `skills`. To redo summaries:

```bash
docker exec rag_db psql -U postgres -d rag_db -c "UPDATE commits SET llm_data = NULL;"
python enrich.py
```

Reloading `schema.sql` also wipes the summaries, so avoid it after a paid run. Each commit sends at
most about 8,000 characters of diff; check the model price before switching `LLM_MODEL`.

## Embeddings and Neo4j

From `backend`, with the virtual environment active:

```bash
python -m ingestion.embed_commits --dry-run
python -m ingestion.embed_commits
python -m ingestion.neo4j_setup
```

`--dry-run` makes no API calls. Commits without a summary are skipped, so run the summaries first.
`neo4j_setup` needs Neo4j running and the graph loaded. For the graph loader and the rest of the app,
see [`docs/local-setup.md`](../../docs/local-setup.md).

## Jira export

Jira Cloud only; this writes NDJSON, not Postgres. Set `JIRA_BASE_URL`, `JIRA_EMAIL` and
`JIRA_API_TOKEN` in `backend/.env`, then from `backend/ingestion`:

```bash
python jira_ingest.py --project PROJ
python jira_ingest.py --jql 'project = PROJ AND updated >= -30d' --limit 50
```

Output goes to `jira_export/` (`--out DIR` changes it) as `projects.ndjson`, `users.ndjson`,
`issues.ndjson`, `issue_comments.ndjson`, `issue_changelog.ndjson`, `issue_worklogs.ndjson` and
`manifest.json`. See [`JIRA_OUTPUT.md`](JIRA_OUTPUT.md) for the record contract and custom field
settings.

## Check the results

```bash
docker exec rag_db psql -U postgres -d rag_db -c \
  "SELECT (SELECT count(*) FROM commits) commits, (SELECT count(*) FROM commits WHERE llm_data IS NOT NULL) summarized, (SELECT count(*) FROM pull_requests) prs;"
docker exec rag_db psql -U postgres -d rag_db -c \
  "SELECT left(sha,7), llm_data FROM commits WHERE llm_data IS NOT NULL LIMIT 3;"
```

## Troubleshooting

- **`401 Unauthorized` from api.github.com:** the Codespace token is rejected. Use
  `env -u GITHUB_TOKEN ...`, or put your own token in `backend/.env`.
- **GitHub rate limit reached:** wait until the time shown, or set `GITHUB_TOKEN` in `backend/.env`;
  a re-run continues where it stopped.
- **`Connection refused`:** the container is not running. Run `docker start rag_db`.
- **`server closed the connection unexpectedly`:** Postgres is still starting; wait a few seconds.
- **`password authentication failed`:** `PG_DSN` is missing or wrong. The quick start puts it in
  `backend/.env`; otherwise set `PGPASSWORD=postgres`.
- **`database "rag_db" does not exist`:** run the `CREATE DATABASE` command from the quick start.
- **`relation "pull_requests" does not exist`:** the database predates PR ingestion. There is no
  migration for those tables yet, so reload `schema.sql` on a fresh database and re-ingest.
- **`column "embedding" does not exist`:** apply
  `migrations/001_add_commit_embeddings.sql` instead of reloading `schema.sql`.
- **`docker run` says the name is already in use:** use `docker start rag_db`.

## Sources: GitHub, Jira, or both

Tables for each source are created by `setup_db.py`:

| Source | File | Where the tables live |
|---|---|---|
| GitHub | `schema.sql` | `public` |
| Jira | `jira_schema.sql` | `jira` schema |
| Join | `jira_github_join.sql` | view `jira.user_github_commits` (email match) |

```bash
python setup_db.py --source jira          # or github, or both (the default)
```

Each file drops its own tables first, so reloading one source does not touch the other. The join view needs both schemas, so it is only created by `--source both`. Reloading `schema.sql` drops the join view too, so run `--source both` again afterwards.

Pick the source for `run.py` with `--source github|jira|both` or `INGEST_SOURCE` in `backend/.env`. The flag wins. A Jira-only run skips the GitHub steps. There is no Jira loader yet, so only the tables exist.

**Warning:** `setup_db.py` (and `schema.sql` by hand) wipes the GitHub tables, the same as before. Back up `rag_db` before reloading.

## Credit

Commit mining uses PyDriller:
Spadini, Aniche, Bacchelli. *PyDriller: Python framework for mining software repositories.*
ESEC/FSE 2018. https://doi.org/10.1145/3236024.3264598
