# Repo ingestion

Loads a GitHub repository's users, commits, files and diffs into Postgres (`rag_db`),
then uses an LLM to summarize each commit. The Postgres data is later loaded into Neo4j.

All commands below are run from this folder (`backend/ingestion/`).

| File | What it does |
|------|--------------|
| `run.py` | Runs `ingest.py` then `enrich.py` in one command. This is the usual entry point. |
| `schema.sql` | Creates the tables. **Drops existing tables first**, so running it wipes the data. |
| `ingest.py` | Pulls commits, parents, files and patches (PyDriller) plus users, contributors and commit-to-account links (GitHub API). Also matches commits with no linked GitHub account to the right person by author name. |
| `enrich.py` | Fills `commits.llm_data` with an LLM summary, task, category, priority and skills for every commit where it is still NULL. |

## One-time setup

```
pip install pydriller psycopg2-binary requests pydantic langchain-openai
```

`langchain-openai` is used to reach Claude through OpenRouter. Only install `langchain-anthropic`
as well if you are using a direct Anthropic key.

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
  `ingest.py` and `enrich.py` both connect with `port=5433` (see the `DB` dict at the top of each).
  If you use a different Postgres, edit `DB`.

After a Codespace restart, start the container again with `docker start rag_db`. If that fails
with an error about the container's layer, remove it with `docker rm -f rag_db`, run the setup
above again, and re-ingest.

## Run the pipeline (`run.py`)

```
export PGPASSWORD=postgres
export ENRICH_KEY=sk-or-...     # type your real key here; not needed with --skip-enrich
env -u GITHUB_TOKEN python run.py --repo owner/name --sample        # newest 5 commits only
env -u GITHUB_TOKEN python run.py --repo owner/name                 # whole repo, then LLM summaries
```

| Option | Meaning |
|--------|---------|
| `--repo owner/name` | Repository to ingest. Defaults to `OWNER` / `REPO` at the top of `ingest.py`. |
| `--since YYYY-MM-DD` | Only commits after this date. Default is full history. |
| `--skip-enrich` | Only ingest into Postgres; do not call the LLM. |
| `--sample` | Only the newest 5 commits, ingested and enriched. Use it to check that the setup works before a full (paid) run. |

Always try `--sample` first. A full run afterwards only does the missing work.

The two steps can also be run on their own:
```
env -u GITHUB_TOKEN python ingest.py --repo owner/name [--since YYYY-MM-DD]
python enrich.py [--limit 5]
```

Re-running is safe: every insert is an upsert, and `llm_data` is never overwritten.

At the end of ingestion, any commit GitHub could not tie to an account (for example one made
with a work email) is linked to the account of other commits with the same author name. This only happens
when the name maps to exactly one account, so two different people with the same name are never
merged. It prints how many commits it matched.

**Switching to a different repo?** Reload the schema first so two repos do not mix:
```
psql -h localhost -p 5433 -U postgres -d rag_db -f schema.sql
```

## How the LLM summaries work (`enrich.py`)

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

One API key, from either provider:

- **OpenRouter** (key starts with `sk-or-`): create one at openrouter.ai/settings/keys and export
  it as `ENRICH_KEY`. The script then uses `anthropic/claude-haiku-5.5` through OpenRouter.
- **Anthropic directly** (key starts with `sk-ant-`): create one at console.anthropic.com. It is
  billed separately from a Claude.ai account.

If `ENRICH_KEY` is set, the script uses OpenRouter; otherwise it uses `ANTHROPIC_API_KEY`. A
separate variable name keeps this key apart from any key other tools (such as Claude Code) use.

**Never paste a key into chat, code or a commit.** Set it only as an environment variable in your
own terminal. If a key is ever exposed, revoke it and create a new one.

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
  (`MAX_PATCH_CHARS_*` at the top of `enrich.py`). The default model is the cheap Claude Haiku 5.5;
  override with `LLM_MODEL=...` (on OpenRouter, slugs look like `anthropic/claude-sonnet-5.5`).
- **Different provider:** only `make_llm()` in `enrich.py` talks to the model. Swap in another
  LangChain chat model (for example `ChatOllama` for a local model) and install that provider's
  package. Everything else stays the same.
- **Reloading `schema.sql` wipes the summaries**, so avoid it after a paid run.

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

## Credit

Commit mining uses PyDriller:
Spadini, Aniche, Bacchelli. *PyDriller: Python framework for mining software repositories.*
ESEC/FSE 2018. https://doi.org/10.1145/3236024.3264598