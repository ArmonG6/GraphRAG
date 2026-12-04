# Local setup: run the app on real data

This guide sets everything up on your own machine, so the chat app answers questions about a real
GitHub repository using the real LLM:

```
GitHub repo -> Postgres -> LLM summaries -> embeddings -> Neo4j -> chat API -> chat UI
```

The example repository is `presmihaylov/todocheck` (about 180 commits). The first run takes about
30 minutes, mostly downloads and waiting for summaries, and costs about 10 cents of OpenRouter credit.

Where PowerShell (Windows) and bash (macOS, Linux, Codespaces) need different commands, both are
shown. Run commands from the repository's root folder unless a step says otherwise.

## 1. Install the tools

| Tool | Tested with | Used for |
|------|-------------|----------|
| Git | 2.46 | getting the code; ingestion reads the repo's history with it |
| Python | 3.11 | the backend and ingestion |
| Node.js | 20 | the chat UI |
| Docker Desktop | 29 | runs Postgres and Neo4j, so you don't install either |

You also need two keys of your own. Never share them or commit them.

- **OpenRouter key:** on openrouter.ai, switch to the CGI-Pitt-Capstone organization (top left),
  open **Keys**, create a key and give it a credit limit. The key is shown only once.
- **GitHub token:** on GitHub, open **Settings → Developer settings → Personal access tokens** and
  generate a token. No extra permissions are needed for a public repository. Ingesting pull
  requests takes about 4 GitHub requests each, more than the 60 an hour allowed without a token.

## 2. Get the code and install the packages

```
git clone https://github.com/ArmonG6/GraphRAG.git
cd GraphRAG
python -m venv backend/.venv
```

Activate the virtual environment. Do this in every new terminal that runs backend commands.

```powershell
backend\.venv\Scripts\Activate.ps1
```
```bash
source backend/.venv/bin/activate          # Git Bash on Windows: source backend/.venv/Scripts/activate
```

If PowerShell refuses to run `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`
once and try again. Then install the backend and frontend packages:

```
pip install -r backend/requirements.txt
cd frontend
npm install
cd ..
```

## 3. Start Postgres and Neo4j

Start Postgres on port 5433, the port `backend/.env.example` points to:

```
docker run -d --name rag_db -e POSTGRES_PASSWORD=postgres -p 5433:5432 -v rag_db_data:/var/lib/postgresql/data postgres:16
```

Wait about 5 seconds, then create the database and its tables:

```
docker exec rag_db psql -U postgres -c "CREATE DATABASE rag_db;"
docker cp backend/ingestion/schema.sql rag_db:/schema.sql
docker exec rag_db psql -U postgres -d rag_db -f /schema.sql
```

If the first command says the connection was closed, Postgres is still starting: wait a few seconds
and run it again. On a new database, the NOTICE lines saying a table "does not exist, skipping" are
normal. `schema.sql` drops and recreates every table, so only use it on an empty database. A
database that already holds data gets newer columns from `backend/ingestion/migrations/` instead.

In Git Bash on Windows, put `MSYS_NO_PATHCONV=1` in front of the `docker cp` and `docker exec ... -f`
commands, because Git Bash otherwise rewrites `/schema.sql` into a Windows path. PowerShell and
macOS or Linux terminals don't need this.

Start Neo4j, choosing your own password in place of `your-password`:

```
docker run -d --name graphrag-neo4j -p 7474:7474 -p 7687:7687 -v graphrag-neo4j-data:/data -e NEO4J_AUTH=neo4j/your-password neo4j:2026.09.0
```

To look at the graph, open Neo4j Browser at http://localhost:7474 (user `neo4j`, your password).
To look at Postgres, use pgAdmin or any other client: host `localhost`, port `5433`, user
`postgres`, password `postgres`.

## 4. Fill in `backend/.env`

```powershell
Copy-Item backend\.env.example backend\.env
```
```bash
cp backend/.env.example backend/.env
```

Open `backend/.env` and fill in your Neo4j password, your OpenRouter key and your GitHub token
(`GITHUB_TOKEN`). The OpenRouter key goes in twice, as `OPENROUTER_API_KEY` and `LLM_API_KEY`.
`PG_DSN` already matches the Postgres from step 3. Every command below reads this file, and the
file is git-ignored.

Some questions are answered with a database query the LLM writes. Those queries use the same Neo4j
login, and can't change anything: each one is checked for writes before it's sent, and runs in a
read-only transaction that Neo4j enforces. On Neo4j Enterprise or Aura you can also give them a
login that can only read, with `NEO4J_READONLY_USER` and `NEO4J_READONLY_PASSWORD`.

## 5. Load a repository

### Ingest and summarize

Ingestion runs from `backend/ingestion`:

```
cd backend/ingestion
python run.py --repo presmihaylov/todocheck --sample
```

`--sample` loads only the newest 5 commits and pull requests, as a quick check. Once that works,
run the same command without `--sample` to load the whole repository. Both are safe to repeat:
each run only does the work that is still missing.

On Windows, the ingest may print a `PermissionError` about a temporary folder ending in
`todocheck`. It's harmless: the library that reads the git history couldn't delete its temporary
copy of the repository, and everything was still stored.

### Summarize the pull requests

From `backend`:

```
cd ..
python -m ingestion.summarize_prs --dry-run
python -m ingestion.summarize_prs
```

The dry run shows how many pull requests are waiting and the prompt for the first one, at no cost.
Run it after the commit summaries: a merged pull request's prompt includes the summary of the
commit it became. Like the commit summaries, it only does the pull requests still missing one.

### Embed, load into Neo4j and index

Still from `backend`:

```
python -m ingestion.embed_summaries --dry-run
python -m ingestion.embed_summaries
```

This embeds the commit and pull request summaries. The dry run shows what would be embedded, at no
cost. Rows without a summary are skipped and counted, so run the summaries first.

Load the data into Neo4j with the graph loader, then index it and score it:

```
python ingestion/sync_github_graph.py
python -m ingestion.neo4j_setup
python -m ingestion.expertise
```

The graph loader copies the users, repositories, commits, files and pull requests (with their
reviews and comments) from Postgres into Neo4j; `--dry-run` shows the counts first, at no cost.
`neo4j_setup` creates the vector indexes and reports how many commits and pull requests are
searchable. `expertise` scores who knows each component (each top-level folder, plus "(root)" for
the files at the top of the repository) and writes the components, the scores and authors without a
GitHub account into Neo4j. It costs nothing; `python -m ingestion.expertise --report` prints the scores instead. To see
them in Neo4j Browser:

```
MATCH (p:Contributor)-[e:EXPERT_IN]->(c:Component) RETURN p, e, c
```

Then check one topic search. It prints each stage, up to where the LLM would write the answer:

```
python -m app.llm.chain --neo4j "Jira API token authentication"
```

## 6. Run the app

Terminal 1, from `backend` with the virtual environment active:

```
RETRIEVAL_BACKEND=neo4j EMBEDDING_PROVIDER=openrouter \
  uvicorn app.api:app --port 8000 --env-file .env
```

The two variables are set here rather than in `.env` so the test suite (which reads `.env`) keeps
running against the stub data with no database. `EMBEDDING_PROVIDER` must be the provider the
commits were embedded with, or every topic search stops with `EmbeddingModelMismatch` — check with
`/health`, which reports `"model":"configured"` once a key is set.

The sign-in page accepts a username and password. Choose **No account yet? Create one** the first
time. Accounts live in rag_db in the `app_users` and `app_user_sessions` tables (created by
`setup_db.py`, or by the API on first use). Passwords are stored as scrypt hashes, never in clear.
The API must be running for sign-in to work, even with `VITE_USE_MOCK=true`.

This terminal shows each step of every question: how it was classified, which commits the search
found and how long each step took, how big the context for the LLM was, and how many of its facts
the answer cites. Set `LOG_LEVEL=DEBUG` in `backend/.env` to also print the full text the LLM reads
and writes.

Terminal 2, from `frontend`: create a file named `.env.local` in the `frontend` folder containing
the line `VITE_USE_MOCK=false`. You only do this once; it switches off the built-in fake answers and
is git-ignored. Then:

```
npm run dev
```

Open http://localhost:5173.

## 7. Check that it works

Questions that work on real data:

- Who worked on Jira API token authentication?
- Who worked on GitLab support?
- Who added support for new programming languages?
- Who built the option to ignore files and folders?
- Who is the expert on the checker component?
- Who has worked on the config folder?
- What has Preslav worked on?
- What is mehdy an expert in?

Each answer cites real commits and people, and the graph below it shows how they connect. Click
**Enlarge graph** to drag and zoom it.

Questions that count, rank, compare or ask "what if" are answered with a read-only database query
the LLM writes. The backend terminal prints each query, and the answer says what it looked for:

- Which components does only one person understand?
- Who reviewed the most pull requests?
- If Preslav left, which components would have no other expert?
- Which components has nobody changed in the last year?
- How many commits were made in the last 6 months?

These answers have no graph below them yet, since query results are rows rather than graph nodes.

Follow-up questions use the chat so far. Ask "Who worked on Jira authentication in 2022?", then
"What about in 2021?": the second is rewritten from the last few turns to stand on its own, and the
answer shows what it was understood as. A question that names its own subject is used as asked.

### Tests and CI

The backend tests run offline, with no keys or databases needed. From `backend`:

```
pytest
```

GitHub runs the same checks on every pull request to `main`, and on every push to `main`
(`.github/workflows/ci.yml`). They show on the pull request as two checks:

- **backend:** a clean install of `requirements.txt` on Python 3.11, then `pytest`.
- **frontend:** `npm ci`, then `npm run build`, which type-checks before it builds.

A red X means one of them failed: click **Details** next to it for the output. To run the frontend
check yourself, from `frontend` (`npm ci` reinstalls `node_modules` from `package-lock.json`):

```
npm ci
npm run build
```

CI has no keys or databases, so the tests that need a live LLM, Neo4j or Postgres
(`RUN_LIVE_TESTS`, `RUN_NEO4J_TESTS`, `RUN_DB_TESTS`) are skipped there, as they are in a plain
`pytest`.

## 8. Day to day

- **After restarting your computer:** `docker start rag_db graphrag-neo4j`.
- **After new summaries or embeddings:** run `python -m ingestion.embed_summaries`, then
  `python ingestion/sync_github_graph.py --only commits,pull_requests`, so Neo4j gets the new vectors.
- **After ingesting new commits or pull requests:** run the graph loader, then
  `python -m ingestion.expertise`, so the scores include them. Each run replaces the previous one.
- **Costs on todocheck:** about 7 cents to summarize all 184 commits, about 3 cents for the 141 pull
  requests, under a hundredth of a cent
  to embed them, and about a tenth of a cent per chat question.

## 9. Troubleshooting

- **Answers mention Ada Park, Sam Lee or an `acme/shop` repo.** That's the fake data. Check that
  `frontend/.env.local` has `VITE_USE_MOCK=false` (restart `npm run dev` after creating it) and
  that `backend/.env` has `RETRIEVAL_BACKEND=neo4j` (restart the API after changing it).
- **Every question gets "I can only answer questions about this repository's contributors and
  code", or the API answers 503 "No language model is configured".** The API is using its fake
  LLM. Check `LLM_PROVIDER=openrouter` and `LLM_API_KEY` in `backend/.env`, and that the API was
  started with `--env-file .env`. `/health` says `"model":"none"` while it is missing.
- **Topic questions find nothing, or the log says `EmbeddingModelMismatch`.** The API's
  `EMBEDDING_PROVIDER` does not match what embedded the commits. Topic search needs summaries and
  embeddings first: `enrich.py`, then `embed_commits.py`, then `sync_github_graph.py --only commits`.
- **Answers are about a repository you never ingested.** Check the picker: with nothing selected
  the answer covers every source, and `sources.sql` rows survive a reload of the schema.
- **Answers suddenly fail, or commands can't reach Neo4j.** Docker Desktop may have paused or
  stopped the container. Run `docker start graphrag-neo4j`, or `docker unpause graphrag-neo4j` if
  Docker Desktop shows it as Paused.
- **`run.py` stops with a GitHub rate-limit message, or warns "no GITHUB_TOKEN set".** Put your
  token in `GITHUB_TOKEN` in `backend/.env` and run it again; it carries on where it stopped. A
  `GITHUB_TOKEN` set in the terminal wins over the file.
- **`docker exec` can't find `/schema.sql`, or looks in `C:/Program Files/Git/...`.** Git Bash
  rewrote the path. Put `MSYS_NO_PATHCONV=1` in front of the command, or run it in PowerShell.
- **File paths in Postgres have backslashes (`checker\checker.go`).** That repository was ingested
  on Windows before ingestion stored paths with `/`. Fix it once, before you ingest again, or the
  next ingest stores a second copy of each file:

  ```
  docker exec rag_db psql -U postgres -d rag_db -c "UPDATE files SET path = replace(path, '\', '/') WHERE strpos(path, '\') > 0;"
  docker exec rag_db psql -U postgres -d rag_db -c "UPDATE commit_files SET previous_filename = replace(previous_filename, '\', '/') WHERE strpos(previous_filename, '\') > 0;"
  ```
- **`embed_summaries` reports rows "waiting for a summary".** For commits, run `python run.py`
  again; for pull requests, `python -m ingestion.summarize_prs`. Both retry the summaries that failed.
- **`embed_summaries` says pull requests were skipped.** The database predates their embedding
  columns: run `backend/ingestion/migrations/002_add_pull_request_embeddings.sql` once, then embed again.
- **`docker run` says the name is already in use.** The container already exists, so start it with
  `docker start rag_db` or `docker start graphrag-neo4j` instead.
- **A port is already in use (5433, 7474, 7687, 8000 or 5173).** Something else is running there,
  often an earlier copy of the same server. Stop it, or start the new one on another port.
