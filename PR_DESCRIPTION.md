# PR draft — Jira ingestion and selection

**Status: this is the description of PR #23**, which is open on `feature/jira-multisource`
(28 commits, 65 files, head `7c2da0a`). Keep it in sync with the branch.

- **Title:** `Jira ingestion and selection: several repos, several Jira sites, answered from the graph`
- **Base:** `main` · **Head:** `feature/jira-multisource`
- **Merge state:** merged up to `main` (which includes #22), no conflicts.

---

## What this does

Turns the two halves of the Jira work into one working source, alongside GitHub, and makes every
source selectable end to end.

### Jira ingestion → Postgres (`jira` schema)
- `jira_ingest.py` fetches issues, comments, changelog and worklogs and now **loads them into
  Postgres** (`jira_load.py`) instead of only writing NDJSON. One normalizer feeds both paths, so
  the export and the database cannot drift.
- `jira_schema.sql` reworked for **several Jira sites**: natural keys are `(site, jira_id)` /
  `(site, key)`, with a `uid` on each table. Before this, two sites sharing `ENG` — or `SCRUM-52` —
  could not coexist at all.

### Several Jira sites, several repositories
- `JIRA_SITES=acme,oss` gives each site its own credentials and project list; a bare `--project ENG`
  is only resolved when one site can have it, otherwise the error names `acme/ENG` / `oss/ENG`.
- `public.sources` (`sources.sql`, never dropped) records every repository and Jira project, whether
  it is selected, and when it last synced. `setup_db.py` applies it for every source.
- `run.py --repo a --repo b --project acme/SCRUM --all`; each source commits as it goes, so a rate
  limit stops one and leaves the rest finished.

### Selectable, end to end
- `POST /chat` takes `{selection: {repos, jira_projects}}`. Topic search, component names, expert
  lookups and the pull-request search are limited to it; a selection with no Jira projects never
  touches Jira.
- The header picker lists `public.sources` (repositories **and** Jira projects, multi-select) and
  writes its selection back, so the app and `run.py --all` share one set. Real
  `GET/POST/PATCH/DELETE /sources`.
- Adding a source starts its ingestion: `POST /sources/{id}/ingest` runs the pipeline as a
  background subprocess per source (max 2 at once), then refreshes the graph when `NEO4J_URI` is
  set. Rows show `ingesting now… (0:42)` → `synced` / `failed: <reason>`.

### Answers that use both sources
- `sync_jira_graph.py` projects the `jira` schema into Neo4j, including
  `(:JiraUser)-[:SAME_PERSON_AS]->(:User)` matched on commit email — the only real link between a
  ticket and someone's commits.
- Topic questions search Jira issues too, citing `[Issue1]` → `"<site>/<KEY>"` (a bare key is not
  unique across sites). A person question also reads the issues they are assigned or filed.
- An issue named by key (`SCRUM-52`) is looked up directly — the key is a property, not indexed
  text. A sprint named in the question (`sprint 2`, `sprint two`) resolves through `IN_SPRINT`.
- The classifier and the Cypher writer know Jira exists, including how to reach a board
  (`project -[:FOR]- board <-[:ON]- sprint`) and that board names are free text.

### Honesty fixes
- No model configured → `503` saying what to set, instead of a plausible "not about this
  repository" answer. `/health` reports `"model":"configured"|"none"`.
- A failed ingestion shows the reason, not a traceback frame — e.g. `404 … — GitHub cannot see that
  repository: it is private, or the owner/name is wrong`.
- The picker no longer flashes the demo repositories while `/sources` is in flight.

## Verified

- **867 tests** pass; `tsc --noEmit` and `vite build` clean. (673 tests on `main` before #22; this
  branch is merged up to `main`, so #22's tests run here too.)
- **Database rebuilt from scratch** and re-ingested through `POST /sources/{id}/ingest`:
  234 commits and 166 pull requests (all summarized and embedded), 60 Jira issues, 3 sprints,
  407 changelog rows; the graph projection is 234 commits, 166 PRs, 60 issues.
- **Pull-request search exercised with real data**, and the repository selection verified both ways:
  the same question scoped to `todocheck` refuses to name another repository's PR.
- Three defects were found by running the merged branch against a real database, and are fixed here:
  - a missing `pull_request_embedding` index (#22's new vector index) failed every topical question
    with `IndexNotFound`; a missing index now answers "nothing matched" and logs the setup command;
  - the pull-request search never received the repository selection on the real backend, so a
    question about one repository could quote another repository's PRs;
  - ingestion started from the app stopped before `expertise.py`, leaving a graph with no
    components or expertise scores: every "who are the main contributors" and "who knows this
    component" question then answered "nothing found". The job now finishes the pipeline, and
    `enrich=true` also runs `summarize_prs.py` and `embed_summaries.py`, which `run.py` does not.

## Running it

```bash
# schema for both sources (drops each source's own tables)
PGPASSWORD=postgres python setup_db.py --source both

# The two graph settings stay on the command line, not in .env, so the test suite
# keeps running against the stub data with no database.
RETRIEVAL_BACKEND=neo4j EMBEDDING_PROVIDER=openrouter \
  uvicorn app.api:app --port 8000 --env-file .env
```

`docs/local-setup.md` and `backend/ingestion/USAGE.md` cover the rest, including the traps:
`EmbeddingModelMismatch`, the `CYPHER 25` requirement that needs a `neo4j:2026.x` image, and a
private repository needing `GITHUB_TOKEN`.

## Not in this PR

- Semantic search over **issues** (word search only; commits and pull requests have embeddings).
- Person activity counts are still per person across repositories, so the repository selection does
  not narrow them.
- Jira sprints have no `number` of their own; matching is on the name (`CONTAINS 'sprint 2'`).
- No CI: SCRUM-60 is still To Do, so every "tests pass" above is a local run.

## Review checklist

- [ ] `pytest` green (`backend/`), `npm run build` green (`frontend/`)
- [ ] `setup_db.py --source both` on a scratch database, then one ingestion of each kind
- [ ] No secrets: `.env`, `frontend/.env.local` are gitignored and absent from the diff
- [ ] `jira_schema.sql` key change reviewed against any database that already holds Jira rows
      (this drops and recreates the `jira` tables)

Relates to SCRUM-41, SCRUM-50, SCRUM-51, SCRUM-52, SCRUM-56, SCRUM-58, SCRUM-61.
