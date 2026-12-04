# Data ingestion

Loads a GitHub repository's commits, files and pull requests into Postgres (`rag_db`), then uses an
LLM to summarize each commit. Jira issues, comments, changelog and worklogs are loaded into their own
schema, and can also be exported to NDJSON. The Postgres data is later loaded into Neo4j.

Commands assume a fresh Codespace. Run them from the repository root unless a section says otherwise.

| File | What it does |
|------|--------------|
| `run.py` | Runs `ingest.py` then `enrich.py` in one command. This is the usual entry point. |
| `schema.sql` | Creates the tables. **Drops existing tables first**, so running it wipes the data. |
| `ingest.py` | Pulls commits, parents, files and patches (PyDriller) plus users, contributors, commit-to-account links and pull requests with their commits, reviews and comments (GitHub API). Also matches commits with no linked GitHub account to the right person by author name. |
| `enrich.py` | Fills `commits.llm_data` with an LLM summary, task, category, priority and skills for every commit where it is still NULL. |
| `summarize_prs.py` | Fills `pull_requests.llm_data` with the same summary fields as `enrich.py` writes for commits, from each pull request's title, description, its author's own comments and, if merged, its files and the summaries of the commits it became. Reviews are left out, as for commits. Run from `backend/` after `enrich.py`: `python -m ingestion.summarize_prs` (`--dry-run` shows one prompt at no cost, `--limit` does a few). |
| `embed_summaries.py` | Embeds the LLM summaries of commits and pull requests for topic search, into their `embedding` columns. Rows without a summary wait for `enrich.py` (commits) or `summarize_prs.py` (pull requests). Run from `backend/`: `python -m ingestion.embed_summaries` (`--dry-run` shows the plan at no cost, `--only commits` or `--only prs` does just one). |
| `sync_github_graph.py` | The graph loader: copies users, repositories, commits, files and pull requests (with their reviews and comments) from Postgres into Neo4j. Safe to re-run. Run from `backend/`: `python ingestion/sync_github_graph.py` (`--dry-run` shows the counts, `--only` runs some steps, `--wipe` deletes everything in Neo4j first, expertise included). |
| `seed_data.sql` | Demo data for testing the graph loader, on ids from 9,000,001 so it can't collide with real data. Run it after `schema.sql`. |
| `neo4j_setup.py` | Creates and checks the Neo4j vector indexes on the commit and pull request embeddings, after the graph is loaded. Run from `backend/`: `python -m ingestion.neo4j_setup`. |
| `expertise.py` | Scores who knows each component (top-level folder, or "(root)") from commits and reviews of other people's pull requests, and writes the components, scores and authors without a GitHub account into Neo4j. Run from `backend/` after the graph loader: `python -m ingestion.expertise` (`--report` prints the scores, `--dry-run` shows what would be written). |
| `jira_schema.sql` | Creates the Jira tables in the `jira` schema. **Drops the Jira tables first**; the GitHub tables in `public` are untouched. |
| `jira_ingest.py` | Loads Jira issues, comments, changelog and worklogs into the `jira` schema, or exports them to NDJSON with `--export-only`. Needs `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`. |
| `setup_db.py` | Creates the tables for one source or both: `--source github`, `jira` or `both`. See [Sources: GitHub, Jira, or both](#sources-github-jira-or-both). |
| `migrations/` | Changes for databases that already hold data. `001_add_commit_embeddings.sql` and `002_add_pull_request_embeddings.sql` add the embedding columns to commits and pull requests without dropping anything. Each is safe to run more than once. |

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

## Jira

Jira Cloud only. Issues, comments, changelog and worklogs go into the `jira` schema, next to the
GitHub tables in `public`. Create the tables once with `python setup_db.py --source jira` (or
`--source both`).

### One site

Put `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` and `JIRA_PROJECTS` in `backend/.env`, then:

```bash
python jira_ingest.py --project PROJ                    # that project
python jira_ingest.py                                  # every project in JIRA_PROJECTS
python jira_ingest.py --project PROJ --since 2026-01-01 --limit 50   # a quick check
```

### Several sites

`JIRA_SITES` lists the aliases, and each alias has its own settings, so one site's token is never
sent to another:

```bash
JIRA_SITES=acme,oss
JIRA_ACME_BASE_URL=https://acme.atlassian.net
JIRA_ACME_EMAIL=you@acme.com
JIRA_ACME_API_TOKEN=...
JIRA_ACME_PROJECTS=SCRUM,ENG
JIRA_OSS_BASE_URL=https://oss.atlassian.net
JIRA_OSS_EMAIL=you@oss.example
JIRA_OSS_API_TOKEN=...
JIRA_OSS_PROJECTS=ENG
```

Then name the site and project, or let each site's `_PROJECTS` decide:

```bash
python jira_ingest.py --project acme/SCRUM --project oss/ENG
python jira_ingest.py                       # every project every site lists
```

A bare `--project ENG` is only accepted when one site lists it; otherwise the error names the
`acme/ENG` and `oss/ENG` forms to choose between.

### What is stored

Safe to re-run: every row is an upsert keyed on the site and Jira's id, so a re-run updates in
place. `issues`, `issue_comments`, `issue_changelog` and `issue_worklogs` are the usual four;
`projects`, `statuses`, `issue_types` and (from the Agile API) `boards` and `sprints` are created as
they are met. A site that restricts the Agile API still gets its issues, just without sprint links.

Two sites can share a project key or issue key, so the natural keys are `(site, jira_id)` and
`(site, key)` and every table has its own `uid`. Atlassian account ids are the same on every site,
so a person is one `jira.users` row.

`--export DIR` also writes the NDJSON files (see [`JIRA_OUTPUT.md`](JIRA_OUTPUT.md)) and
`--export-only DIR` writes them without touching Postgres, which is handy for a dump or a bug
report.

### Into the graph

After the GitHub projection has run (it creates the `:User` nodes), run from `backend/`:

```bash
python ingestion/sync_jira_graph.py --dry-run
python ingestion/sync_jira_graph.py
```

That adds `(:JiraProject)`, `(:JiraIssue)`, `(:JiraUser)`, `(:JiraBoard)` and `(:JiraSprint)` with
their edges, plus `(:JiraUser)-[:SAME_PERSON_AS]->(:User)` for the people whose Jira email matches a
commit email (the same evidence as the `jira.user_github_commits` view). `--only issues` refreshes
one step, `--wipe` deletes only the Jira nodes.

## The sources registry

`public.sources` (created by `sources.sql`; the API and `run.py` create it when it is missing) lists every repository and Jira
project that has been ingested, whether it is selected (the ones questions are answered from), and
when it last synced. The API reads and writes it (`GET/POST /sources`, `PATCH /sources/{id}`), and
`run.py --all` ingests everything selected.

It only ever adds: reloading `schema.sql` or `jira_schema.sql` wipes that source's data, not the
list.

## Starting an ingestion from the app

`backend/app/ingest_jobs.py` runs the same commands for you, one background job per source:

```bash
curl -X POST localhost:8000/sources/1/ingest                  # start (202), one process, background
curl -X POST "localhost:8000/sources/1/ingest?enrich=true"    # ... and summarize every commit (LLM, slow)
curl localhost:8000/ingest                                    # how it is going
```

In the UI, adding a repository or Jira project starts it, and clicking a row that says
"not ingested yet" or "failed" starts (or retries) it. The row then shows "ingesting now…"
and finally "synced …" or "failed: <why>".

What runs, one step after another:

1. `run.py --source github|jira …`, the ingest itself (a repository's with `--skip-enrich`:
   its summaries are the next step, so the panel can tell the two apart);
2. with `enrich=true`: `enrich.py`, `summarize_prs.py` and `embed_summaries` (one LLM call per
   commit and per pull request still without a summary, in every repository);
3. **when `NEO4J_URI` is set**: the graph projection (`sync_github_graph.py` /
   `sync_jira_graph.py`), then `expertise.py` for a repository. Without Neo4j there is nowhere
   to project to, and the job still counts as successful.

At most two jobs run at once; a third is refused (409) rather than queued.

The API process needs the same settings the command needs: `PGPASSWORD` or `PG_DSN`, and
`GITHUB_TOKEN` (pull requests cost about 4 requests each; without a token the run stops at
60 requests an hour, keeps the commits, and says so). Jobs live in the API process: restart
it and `/ingest` is empty, while `sources.last_synced_at` and `sources.last_error` keep the
lasting record. `run.py` writes them for its own step, and the API writes them again when the
whole job ends, so a failure in a later step (a summary, the graph) is recorded too, and a later
successful run clears it.

## Projects

A **project** is a workspace one person owns, holding any number of repositories and any number of
Jira boards. It is app data, not ingested data, so it survives a schema reload.

| Table | What it holds |
|---|---|
| `projects` | `owner_email` (the signed-in user), `owner_id` (their GitHub account, when known), `slug`, `name`, `description` |
| `project_repositories` | which repositories are in it, by name (`owner/name`), so one can be added before it is ingested — many-to-many, so a repository can be in several projects |
| `project_jira_boards` | which Jira boards are in it, as `(site, board_jira_id)`, with the board's `jira_project_key` |

```sql
-- one project with a repository and a board (the app does this through /projects)
INSERT INTO projects (owner_email, slug, name) VALUES ('you@example.com', 'contrib', 'Contribution Intelligence');
INSERT INTO project_repositories (project_id, full_name)
  SELECT p.id, 'ArmonG6/GraphRAG' FROM projects p WHERE p.slug = 'contrib';
INSERT INTO project_jira_boards (project_id, site, board_jira_id, jira_project_key)
  SELECT p.id, 'nischalkharel7.atlassian.net', 1, 'SCRUM' FROM projects p WHERE p.slug = 'contrib';

-- the boards, resolved to their names (with the Jira project they belong to)
SELECT * FROM public.project_jira_boards_resolved WHERE project_slug = 'contrib';
```

**Why the references are loose.** `users`, `repositories` and `jira.boards` are all dropped and
recreated by `schema.sql` and `jira_schema.sql`. A foreign key from a project into any of them would
either make those reloads fail or take the projects down with them. So a project stores the ids and
joins with `LEFT JOIN`: a board that was never ingested, or a repository that has not been
re-ingested yet, simply has no matching row — the project keeps its membership, and the join starts
resolving again as soon as the data is back. Repository ids come from GitHub and do not change
between ingests.

The API applies `projects.sql` the first time a projects request finds its tables missing, so a
database set up before projects gets them without a reload; do not run `setup_db.py` for them, it
also wipes the GitHub data. On a new database, `python setup_db.py --source github|both` applies it
after the schema; `--source jira` does not, because a project needs the GitHub tables. The API, the
UI and the layers that can be replaced on their own are described in
[`docs/projects.md`](../../docs/projects.md).

## Several repositories and projects at once

```bash
python run.py --repo owner/one --repo owner/two            # both, then LLM summaries
python run.py --repo owner/one --project acme/SCRUM        # a repository and a Jira project
python run.py --all --skip-enrich                          # every selected source
python run.py --source jira --project acme/SCRUM           # Jira only
```

Each repository and project commits as it goes, so a rate limit or an expired token stops that one
source and leaves the others finished.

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
| Registry | `sources.sql` | `public.sources` (never dropped; see above) |
| Projects | `projects.sql` | `public.projects` + the repository and board links (never dropped) |
| GitHub | `schema.sql` | `public` |
| Jira | `jira_schema.sql` | `jira` schema |
| Join | `jira_github_join.sql` | view `jira.user_github_commits` (email match) |

```bash
python setup_db.py --source jira          # or github, or both (the default)
```

Each file drops its own tables first, so reloading one source does not touch the other. The join view needs both schemas, so it is only created by `--source both`. Reloading `schema.sql` drops the join view too, so run `--source both` again afterwards.

Pick the source for `run.py` with `--source github|jira|both` or `INGEST_SOURCE` in `backend/.env`. The flag wins. A Jira-only run skips the GitHub steps; see [Jira](#jira) for how a Jira project is named.

**Warning:** `setup_db.py` (and `schema.sql` by hand) wipes the GitHub tables, the same as before. Back up `rag_db` before reloading.

## Credit

Commit mining uses PyDriller:
Spadini, Aniche, Bacchelli. *PyDriller: Python framework for mining software repositories.*
ESEC/FSE 2018. https://doi.org/10.1145/3236024.3264598
