# Repo ingestion

Loads a GitHub repository's users, commits, files and diffs into Postgres (`rag_db`),
then uses an LLM to summarize each commit. The Postgres data is later loaded into Neo4j.

| File | What it does |
|------|--------------|
| `schema.sql` | Creates the tables. **Drops existing tables first**, so running it wipes the data. |
| `ingest.py` | Pulls commits, parents, files and patches (PyDriller) plus users, contributors and commit-to-account links (GitHub API). |
| `enrich.py` | Fills `commits.llm_data` with an LLM summary, task, category, priority and skills for every commit where it is still NULL. |

## One-time setup

```
pip install pydriller psycopg2-binary requests langchain-anthropic
```

### Start Postgres (Docker, e.g. in a Codespace)

```
docker run -d --name ragdb -e POSTGRES_PASSWORD=postgres -p 5433:5432 postgres:16
export PGPASSWORD=postgres
psql -h localhost -p 5433 -U postgres -c "CREATE DATABASE rag_db;"
psql -h localhost -p 5433 -U postgres -d rag_db -f "repo ingestion/schema.sql"
```

Port 5433 is used so it does not clash with any Postgres already on 5432.
`ingest.py` and `enrich.py` both connect with `port=5433` (see the `DB` dict at the top of each).
If you use a different Postgres, edit `DB`.

After a Codespace restart, start the container again with `docker start ragdb`.

## Ingest a repository

1. Set the target repo at the top of `ingest.py`:
   ```python
   OWNER = "presmihaylov"
   REPO = "todocheck"
   ```
2. Choose a date range (also at the top). `SINCE = None` means full history.
3. Run it from the project root:
   ```
   env -u GITHUB_TOKEN PGPASSWORD=postgres python "repo ingestion/ingest.py"
   ```

Re-running is safe: every insert is an upsert, and `llm_data` is never overwritten.

**Switching to a different repo?** Reload the schema first so two repos do not mix:
```
psql -h localhost -p 5433 -U postgres -d rag_db -f "repo ingestion/schema.sql"
```

## Run the LLM summaries (`enrich.py`)

Reads every commit where `llm_data IS NULL`, sends the commit message, file list and truncated
diffs to an LLM, and stores the result as JSON text in `commits.llm_data`:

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

- An Anthropic API key (created at console.anthropic.com; billed separately from a Claude.ai
  account). Ask the team who owns it. **Not set up yet.**
- `langchain-anthropic` installed, and added to the project requirements next to `langchain-core`:
  ```
  pip install langchain-anthropic
  ```

### Run

```
export ANTHROPIC_API_KEY=sk-ant-...
export PGPASSWORD=postgres
python "repo ingestion/enrich.py" --limit 5   # test on 5 commits first and check the output
python "repo ingestion/enrich.py"             # then everything still NULL
```

Expected output is one line per commit (`[3/184] a1b2c3d bugfix  Fixes ...`) and a final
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
  (`MAX_PATCH_CHARS_*` at the top of `enrich.py`). The default model is the cheap
  `claude-haiku-5-5`; override with `LLM_MODEL=...`.
- **Different provider:** only `make_llm()` in `enrich.py` talks to the model. Swap the
  `ChatAnthropic(...)` line for another LangChain chat model (for example `ChatOpenAI` or
  `ChatOllama` for a local model) and install that provider's package. Everything else stays the same.

## Check the results

```
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT count(*) FROM commits;"
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT left(sha,7), llm_data FROM commits WHERE llm_data IS NOT NULL LIMIT 5;"
psql -h localhost -p 5433 -U postgres -d rag_db -c "SELECT count(*) FROM commits WHERE llm_data IS NULL;"
```

## Troubleshooting

- **`401 Unauthorized` from api.github.com:** the Codespace's built-in `GITHUB_TOKEN` is rejected
  for these calls. Run with `env -u GITHUB_TOKEN ...`, or set `GITHUB_TOKEN` to your own personal
  access token for a higher rate limit (5000/hr instead of 60/hr).
- **`password authentication failed`:** `PGPASSWORD` is not set in this terminal. Exports do not
  carry across terminals, so set it again, or prefix the command like the examples above.
- **`Connection refused`:** the container is not running. Check `docker ps`, then `docker start ragdb`.
- **Commits with `author_id` NULL:** the commit email is not tied to a GitHub account. The raw
  `author_name` and `author_email` are kept so they can be matched later.

## Credit

Commit mining uses PyDriller:
Spadini, Aniche, Bacchelli. *PyDriller: Python framework for mining software repositories.*
ESEC/FSE 2018. https://doi.org/10.1145/3236024.3264598