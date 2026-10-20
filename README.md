# [CGI] Agentic Expertise Mapping with GraphRAG

Analyzes a real GitHub repository to work out who knows what. The tool collects each contributor's
commits, summarizes their work with an LLM, and stores the results in a knowledge graph that also
captures the structure of the code. A chat interface uses GraphRAG to answer questions such as:

- Who is the subject matter expert for a given component?
- Which components does only one person understand?
- If a contributor left the team, which parts of the system would be most at risk?

## How it works

```
GitHub repo -> ingestion (Postgres) -> LLM summaries -> graph load (Neo4j) -> GraphRAG chat
```

1. **Ingest** commits, file changes, diffs and contributors into PostgreSQL.
2. **Enrich** each commit with an LLM summary, component, category, priority and skills.
3. **Load** the data into a Neo4j graph (users, repositories, commits, files and their relationships).
4. **Answer** questions through a chat interface that retrieves from the graph and the database.

## Repository layout

| Folder | Contents |
|--------|----------|
| `backend/ingestion/` | Writes the data: Postgres schema, GitHub ingestion and LLM enrichment. See [`backend/ingestion/USAGE.md`](backend/ingestion/USAGE.md) for how to run it. |
| `backend/retrieval/` | Reads the data: read-only Cypher runner, vector search and graph traversal over Neo4j (currently answered from stub data until the graph loader exists). |
| `backend/app/` | LLM agent steps: query classification, context assembly and answer generation with citation checking. |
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
3. Run it on the whole repo: `env -u GITHUB_TOKEN python run.py --repo owner/name`
   (add `--skip-enrich` to ingest without calling the LLM).

Running the backend tests:

```
cd backend
pip install -r requirements.txt
pytest
```

## Secrets

Never commit API keys or tokens. Set them as environment variables in your own terminal, or as
Codespaces secrets. If a key is ever exposed, revoke it and create a new one.

## Status

- Working: Postgres schema, GitHub ingestion with identity matching, LLM commit enrichment (tested on todocheck).
- Planned: Neo4j graph loader, pull request and review collection, expertise scoring, documentation and Jira ingestion.

## Team

Nischal Kharel, Gavin Fehl, Ismail Miloua, Armon Ganjavian