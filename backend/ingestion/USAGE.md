# Repo ingestion

Loads a GitHub repository's users, commits, files and diffs, plus its pull requests with their
reviews and comments, into Postgres (`rag_db`), then uses an LLM to summarize each commit. The Postgres data is later loaded into Neo4j.

All commands below are run from this folder (`backend/ingestion/`).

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
| `migrations/` | Changes for databases that already hold data. `001_add_commit_embeddings.sql` adds the embedding columns without dropping anything. |

## One-time setup

```
pip install -r ../requirements.txt
```

This installs the whole backend, including `langchain-openai`, which `enrich.py` uses to call
models through OpenRouter.

### Start Postgres (Docker, e.g. in a Codespace)

```
docker run -d --name rag_db -e POSTGRES_PASSWORD=postgres -p 5433:5432 -v rag_db_data:/var/lib/postgresql/data postgres:16
sleep 5
export PGPASSWORD=postgres
psql -h localhost -p 5433 -U postgres -c "CREATE DATABASE rag_db;"
psql -h localhost -p 5433 -U postgres -d rag_db -f schema.sql
```

- `sleep 5` gives Postgres time to start. Without it the next commands fail with
  "server closed the connection unexpectedly".
- `-v rag_db_data:...` keeps the data in a Docker volume so it survives container restarts.
- Port 5433 is used so it does not clash with any Postgres already on 5432.
  Without `PG_DSN` (see "Settings" below), `ingest.py` and `enrich.py` connect to this container
  on port 5433 (the `DB` dict at the top of each). For a different Postgres, set `PG_DSN`.

After a Codespace restart, start the container again with `docker start rag_db`. If that fails
with an error about the container's layer, remove it with `docker rm -f rag_db`, run the setup
above again, and re-ingest.

## Run the pipeline (`run.py`)

```
export PGPASSWORD=postgres
export ENRICH_KEY=sk-or-...     # type your real key here; not needed with --skip-enrich
env -u GITHUB_TOKEN python run.py --repo owner/name --sample        # newest 5 commits and 5 PRs
env -u GITHUB_TOKEN python run.py --repo owner/name                 # whole repo, then LLM summaries
```

| Option | Meaning |
|--------|---------|
| `--repo owner/name` | Repository to ingest. Defaults to `OWNER` / `REPO` at the top of `ingest.py`. |
| `--since YYYY-MM-DD` | Only commits and PRs after this date (PRs by creation date). Default is full history. |
| `--skip-prs` | Do not ingest pull requests, reviews and comments. |
| `--skip-enrich` | Only ingest into Postgres; do not call the LLM. |
| `--sample` | Only the newest 5 commits and 5 PRs, ingested and enriched. Use it to check that the setup works before a full (paid) run. |

Always try `--sample` first. A full run afterwards only does the missing work.

### Settings

Instead of exporting them in every terminal, the settings can go in `backend/.env` (copy
`backend/.env.example`), which is git-ignored:

| Setting | Used for |
|---------|----------|
| `PG_DSN` | The Postgres to use, e.g. `postgresql://postgres:postgres@localhost:5433/rag_db`. Without it: the container above, with `PGPASSWORD`. |
| `OPENROUTER_API_KEY` | The summaries' OpenRouter key. `ENRICH_KEY` wins when it is set. |
| `GITHUB_TOKEN` | Your GitHub token, see "Pull requests need a GitHub token" below. |

Anything set in the terminal wins over the file. In a Codespace, keep `env -u GITHUB_TOKEN` in
front of the command so the built-in token doesn't hide the one in the file.

The two steps can also be run on their own:
```
env -u GITHUB_TOKEN python ingest.py --repo owner/name [--since YYYY-MM-DD] [--skip-prs]
python enrich.py [--limit 5]
```

Re-running is safe: every insert is an upsert, and `llm_data` is never overwritten.

At the end of ingestion, any commit GitHub could not tie to an account (for example one made
with a work email) is linked to the account of other commits with the same author name. This only happens
when the name maps to exactly one account, so two different people with the same name are never
merged. It prints how many commits it matched.

### Pull requests need a GitHub token

Each pull request takes about 4 GitHub API requests (its commits, reviews, and two kinds of
comments). Without a token you get 60 requests an hour, which covers `--sample` but not a full
repo: todocheck's 140 PRs need about 560. Create a personal access token at
github.com/settings/tokens (a fine-grained token with read-only access to public repositories is
enough) and use it instead of the Codespace's built-in token:
```
export GITHUB_TOKEN=github_pat_...     # your own token; replaces the built-in one in this terminal
python run.py --repo owner/name        # no `env -u GITHUB_TOKEN` now
```
PRs are saved one at a time. If the rate limit runs out anyway, the run stops with the time it
resets, keeps the commits and the PRs already stored, and a re-run fills in the rest.

What is stored:
- `pull_requests`: title, body, state, author, created/closed/merged dates, `merge_commit_sha`.
- `pull_request_commits`: the commits on the PR branch.
- `pull_request_reviews`: each submitted review (APPROVED, CHANGES_REQUESTED, COMMENTED or
  DISMISSED), with reviewer and text.
- `pull_request_comments`: `conversation` comments on the PR page, and `review` comments on a
  line of the diff (with the file `path`).

**Squash-merged PRs:** their branch commits never land on the default branch, so
`pull_request_commits` matches nothing in `commits`. The commit that did land is
`pull_requests.merge_commit_sha`. See the comment in `schema.sql`.

**Already have data from before PRs were added?** Reloading `schema.sql` would wipe it,
summaries included. Add just the new tables instead:
```
sed -n '/^CREATE TABLE pull_requests/,/^COMMIT;/p' schema.sql | sed '1i BEGIN;' | psql -h localhost -p 5433 -U postgres -d rag_db
```

**Switching to a different repo?** Reload the schema first so two repos do not mix:
```
psql -h localhost -p 5433 -U postgres -d rag_db -f schema.sql
```

## How the LLM summaries work (`enrich.py`)

Reads every commit where `llm_data IS NULL`, sends the commit message, file list and truncated
diffs to an LLM, and stores the result as JSON text in `commits.llm_data`.

If the commit came from a pull request (squash-merged from it, or on its branch), the prompt also
gets the PR's title, description and the PR author's own comments, which often explain *why* the
change was made. Reviews and other people's comments are left out, so a summary never credits the
author with a reviewer's idea. Run ingestion (with PRs) before enrichment to get this; `run.py`
does them in that order.

Result shape:

```json
{
  "summary":  "One sentence on what the commit does and why",
  "task":     "short-kebab-case-component-name",
  "category": "feature | bugfix | refactor | docs | test | chore",
  "priority": "critical | high | normal | low",
  "skills":   ["python", "git"]
}
```

### Prerequisites

An OpenRouter key (starts with `sk-or-`): create one at openrouter.ai/settings/keys and put it in
`backend/.env` as `OPENROUTER_API_KEY`, or export it as `ENRICH_KEY`, which wins when both are set.
`ENRICH_KEY` is a separate name on purpose, so a key exported in the terminal never gets mixed up
with keys other tools use.

The model can be anything OpenRouter offers. The default is `anthropic/claude-haiku-5.5`; pick
another with `LLM_MODEL`, using the slug from openrouter.ai/models:
```
export LLM_MODEL=openai/gpt-5-mini
```
The model must support tool calling, which `enrich.py` uses to get structured output back. Most
current models do; OpenRouter shows it on each model's page.

**Never paste a key into chat, code or a commit.** Set it only in your own terminal or in
`backend/.env`. If a key is ever exposed, revoke it and create a new one.

### Output

One line per commit (`[3/184] a1b2c3d bugfix  Fixes ...`) and a final
`Done: N analyzed, M failed` line.

### Behavior worth knowing

- **Resumable:** each commit is saved on its own, so you can stop (Ctrl+C) and restart. Only
  rows still NULL are processed.
- **Failures:** a commit that errors after 3 retries is skipped and counted as failed. Re-run to
  retry just those.
- **Redo some or all summaries:** set them back to NULL, then run again.
  ```
  psql -h localhost -p 5433 -U postgres -d rag_db -c "UPDATE commits SET llm_data = NULL;"
  ```
- **Cost control:** each commit sends at most about 8,000 characters of diff
  (`MAX_PATCH_CHARS_*` at the top of `enrich.py`). The default model, Claude Haiku 5.5, is cheap;
  check the price before switching `LLM_MODEL` to a larger one, and use `--sample` first.
- **Switching models mid-way:** only commits still NULL are processed, so a re-run with a new
  `LLM_MODEL` leaves earlier summaries as they are. Set them back to NULL (above) to redo them all
  with the same model.
- **Reloading `schema.sql` wipes the summaries**, so avoid it after a paid run.

## Check the results

```
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT count(*) FROM commits;"
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT left(sha,7), llm_data FROM commits WHERE llm_data IS NOT NULL LIMIT 5;"
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT count(*) FROM commits WHERE llm_data IS NULL;"
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT (SELECT count(*) FROM pull_requests) prs, (SELECT count(*) FROM pull_request_reviews) reviews, (SELECT count(*) FROM pull_request_comments) comments;"
```

## Troubleshooting

- **`401 Unauthorized` from api.github.com:** the Codespace's built-in `GITHUB_TOKEN` is rejected
  for these calls. Run with `env -u GITHUB_TOKEN ...`, or set `GITHUB_TOKEN` to your own personal
  access token for a higher rate limit (5000/hr instead of 60/hr).
- **`Stopped during pull requests: GitHub API rate limit reached`:** wait until the time shown, or
  set `GITHUB_TOKEN` to your own token (see "Pull requests need a GitHub token"), then re-run.
- **`relation "pull_requests" does not exist`:** your database predates PR ingestion. Add the new
  tables with the `sed ... | psql` command in that section.
- **`password authentication failed`:** `PGPASSWORD` is not set in this terminal. Exports do not
  carry across terminals, so set it again, or set `PG_DSN` in `backend/.env`, which holds the
  password.
- **`Connection refused`:** the container is not running. Check `docker ps`, then `docker start rag_db`.
- **`server closed the connection unexpectedly`:** Postgres is still starting. Wait a few seconds
  and try again.
- **`database "rag_db" does not exist`:** this is a fresh container. Run the `CREATE DATABASE` and
  `schema.sql` commands from the setup section, then re-ingest.
- **`syntax error near unexpected token newline`:** a command contained `<...>` angle brackets.
  Replace the whole placeholder, brackets included, with the real value.
- **Commits with `author_id` NULL:** the commit email is not tied to a GitHub account and the author
  name did not match a single account. The raw `author_name` and `author_email` are kept so they
  can be matched later.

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