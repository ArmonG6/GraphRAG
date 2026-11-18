# [CGI] Agentic Expertise Mapping with GraphRAG

Analyzes a real GitHub repository to work out who knows what. The tool collects each contributor's
commits, summarizes their work with an LLM, and stores the results in a knowledge graph that also
captures the structure of the code. A chat interface uses GraphRAG to answer questions such as:

- Who is the subject matter expert for a given component?
- Which components does only one person understand?
- If a contributor left the team, which parts of the system would be most at risk?

## How it works

```
GitHub repo -> ingestion (Postgres) -> LLM summaries -> embeddings -> graph load (Neo4j) -> GraphRAG chat
```

1. **Ingest** commits, file changes, diffs and contributors into PostgreSQL.
2. **Enrich** each commit and pull request with an LLM summary, component, category, priority and skills.
3. **Embed** each summary as a vector, so topics can be searched by meaning.
4. **Load** the data into a Neo4j graph (users, repositories, commits, pull requests, files and their
   relationships), with vector indexes on the commit and pull request embeddings.
5. **Answer** questions through a chat interface that retrieves from the graph and the database.

## Repository layout

| Folder | Contents |
|--------|----------|
| `backend/ingestion/` | Writes the data: Postgres schema, GitHub and Jira ingestion, LLM enrichment, embeddings and the Neo4j vector indexes. See [`backend/ingestion/USAGE.md`](backend/ingestion/USAGE.md) for how to run it. |
| `backend/retrieval/` | Reads the data: read-only Cypher runner, topic search over the commit embeddings and graph traversal over Neo4j. Answers from stub data unless `RETRIEVAL_BACKEND=neo4j`. |
| `backend/app/` | The HTTP API (`/chat`, `/chat/stream`, `/sources`) and the LLM agent steps: query classification, context assembly and answer generation with citation checking. |
| `backend/tests/` | Tests for retrieval and the LLM steps. |
| `frontend/` | Chat interface. |

## Tech stack

Python, FastAPI, LangChain, PostgreSQL, Neo4j, HTML/CSS/JS, an LLM accessed through OpenRouter,
with Jira and Confluence for project management.

## Getting started

Running the data pipeline on a repository. Full setup and troubleshooting are in
[`backend/ingestion/USAGE.md`](backend/ingestion/USAGE.md).

1. Start Postgres in Docker and load `backend/ingestion/schema.sql`.
2. From `backend/ingestion/`, check that everything works on the newest 5 commits:
   ```
   export PGPASSWORD=postgres
   export ENRICH_KEY=sk-or-...    # your OpenRouter key
   env -u GITHUB_TOKEN python run.py --repo owner/name --sample
   ```
3. Run it on the whole repo: `python run.py --repo owner/name`, with your own GitHub token
   exported as `GITHUB_TOKEN`. Pull requests take about 4 API requests each, more than the 60/hour
   allowed without one. Add `--skip-enrich` to skip the LLM, or `--skip-prs` to skip pull requests.

### Run the chat app

The frontend calls `POST /chat` on the backend API. By default retrieval answers from the stub data
in `backend/retrieval/stub_data.py` (a fake `acme/shop` repo); [Run on real data](#run-on-real-data)
switches it to the ingested repo.

```
# terminal 1: the API, using any OpenRouter model
cd backend
LLM_PROVIDER=openrouter LLM_API_KEY=sk-or-... uvicorn app.api:app --port 8000

# terminal 2: the frontend, calling the API instead of its built-in mock
cd frontend
npm install
VITE_USE_MOCK=false npm run dev
```

Open http://localhost:5173. `CHAT_MODEL` picks the model (default `anthropic/claude-haiku-5.5`).
Without `LLM_PROVIDER`, the API uses a fake model that refuses every question.

**Codespaces in a browser:** the page cannot reach `localhost:8000`, so point it at the forwarded
address and allow that origin (`$CODESPACE_NAME` is set in every Codespaces terminal):
```
CORS_ORIGINS=https://$CODESPACE_NAME-5173.app.github.dev LLM_PROVIDER=openrouter LLM_API_KEY=sk-or-... uvicorn app.api:app --port 8000
VITE_USE_MOCK=false VITE_API_URL=https://$CODESPACE_NAME-8000.app.github.dev npm run dev
```
Then set port 8000 to Public in the Ports tab while testing (a 401 in the browser console means it
is still Private), and set it back to Private afterwards: anyone with the URL can spend your key.

### Run on real data

Topic questions such as "Who worked on Jira API token authentication?" can be answered from the
ingested repo through Neo4j, and so can expert and person questions such as "Who is the expert on
the checker component?" and "What has Preslav worked on?", from expertise scores per component.
For a complete setup from scratch, with every command, see
[`docs/local-setup.md`](docs/local-setup.md).

1. Copy `backend/.env.example` to `backend/.env` and fill it in (`backend/.env` is git-ignored).
2. Ingest and enrich the repo (see [Getting started](#getting-started)). A database created before
   the embedding columns existed gets them from
   `backend/ingestion/migrations/001_add_commit_embeddings.sql` and
   `002_add_pull_request_embeddings.sql`, which drop nothing.
3. From `backend/`, summarize the pull requests, then embed the commit and pull request summaries
   (add `--dry-run` to either first to see what it would do, at no cost):
   ```
   python -m ingestion.summarize_prs
   python -m ingestion.embed_summaries
   ```
4. Load the data into Neo4j with the graph loader, then create and check the vector indexes, and
   score who knows each component:
   ```
   python ingestion/sync_github_graph.py
   python -m ingestion.neo4j_setup
   python -m ingestion.expertise
   ```
5. Check one topic search, printing every stage up to the answer:
   ```
   python -m app.llm.chain --neo4j "Jira API token authentication"
   ```
6. Start the API with the settings from `backend/.env`, then the frontend as above:
   ```
   uvicorn app.api:app --port 8000 --env-file .env
   ```

### Run the backend tests


```
cd backend
pip install -r requirements.txt
pytest
```

## Secrets

Never commit API keys or tokens. Set them as environment variables in your own terminal, or as
Codespaces secrets. If a key is ever exposed, revoke it and create a new one.

## Status

- Working: Postgres schema, GitHub ingestion with identity matching, pull request, review and
  comment ingestion, LLM commit enrichment (tested on todocheck), the Neo4j graph loader (pull
  requests included), commit embeddings with topic search over Neo4j, expertise scores per component
  with expert, contributor and person lookups over Neo4j, the question-answering pipeline, and the
  chat UI talking to it through `POST /chat`.
- Working, multi-source: Jira ingestion into the `jira` schema from several Jira sites at once,
  several repositories in one database, the `public.sources` registry the app reads and writes
  (`GET/POST /sources`), a header picker that sends the selected sources with each question, and
  answers that cite Jira issues next to the commits and pull requests (a person's own issues too),
  and ingestion started from the app (`POST /sources/{id}/ingest`, a background job per source).
- Planned: pull request summaries and search, documentation ingestion, and semantic search over
  issues (they are searched by words today, as they carry no embeddings).

## Team

Nischal Kharel, Gavin Fehl, Ismail Miloua, Armon Ganjavian