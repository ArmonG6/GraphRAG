# Projects

A **project** is a workspace one person owns. It holds any number of repositories and any
number of Jira boards, and it is only a view of what has already been ingested — a project
never starts an ingestion.

```
projects ──< project_repositories >── repositories
    └────< project_jira_boards   >── (site, jira_id)
```

| Column | Meaning |
|---|---|
| `owner_email` | the signed-in user (the app's email sign-in today) |
| `owner_id` | their GitHub account (`public.users.id`) when one is known, else NULL |
| `slug` | unique short handle: URLs, the picker, the CLI |
| `name`, `description` | what it is called |

## Three layers, each replaceable on its own

The feature is split so that the database, the API and the UI can change independently:

| Layer | File | Replace it if... |
|---|---|---|
| Schema | `backend/ingestion/projects.sql` | you want a different model. The API creates these tables the first time it needs them, so a database set up before projects needs no reload (`setup_db.py` would also wipe the GitHub data). Never dropped, like `sources.sql`. |
| SQL | `backend/app/projects_store.py` | you want different queries or a different store. Every function takes an open cursor; nothing else imports psycopg2 for projects. |
| Transport | `backend/app/projects_api.py` | you want a different API shape. One line in `app/api.py` (`app.include_router(projects_router)`) mounts it. |
| UI | `frontend/src/api/projects.ts` + `frontend/src/ProjectsPanel.tsx` | you want a different screen. It adds no CSS and touches `App.tsx` only through one import, one state flag and one header button. |

Nothing else in the codebase reads the projects tables, so a rewrite of any layer breaks only
the layer below it.

## Why the references to repositories and boards are not foreign keys

`users`, `repositories` and `jira.boards` are all dropped and recreated by `schema.sql` and
`jira_schema.sql`. A foreign key from a project into any of them would either block those
reloads or take the projects down with them. A project therefore stores the ids and joins with
`LEFT JOIN`:

- a board that has not been ingested yet still belongs to the project, and shows without a name
  (`public.project_jira_boards_resolved` resolves it once it is ingested);
- a repository reconnects after a re-ingest, because `repositories.id` is GitHub's id and does
  not change.

Tested by reloading both data schemas three times in a scratch database: the project and its
links survive, and the repository link resolves again once the repository is back.

## API

| Method & path | Body | Answers |
|---|---|---|
| `GET /projects` | — | every project with its repositories and boards |
| `GET /projects?owner=you@example.com` | — | one person's projects |
| `POST /projects` | `{slug, name, owner_email, description?}` | 201, or 409 if the slug is taken |
| `GET /projects/{id}` | — | the project, or 404 |
| `PATCH /projects/{id}` | `{name?, description?}` | the updated project |
| `DELETE /projects/{id}` | — | 204; the repositories and boards are untouched |
| `POST /projects/{id}/repositories` | `{full_name}` | 201, or 422 if it is not ingested |
| `DELETE /projects/{id}/repositories/{repository_id}` | — | the updated project |
| `POST /projects/{id}/boards` | `{site, board_jira_id, jira_project_key?}` | 201; the board need not be ingested |
| `DELETE /projects/{id}/boards/{site}/{board_jira_id}` | — | the updated project |
| `GET /projects/available-sources` | — | what can be added: ingested repositories and boards |

```bash
curl -s localhost:8000/projects/available-sources
curl -s -X POST localhost:8000/projects -H 'Content-Type: application/json' \
  -d '{"slug":"contrib","name":"Contribution Intelligence","owner_email":"you@example.com"}'
curl -s -X POST localhost:8000/projects/1/repositories -H 'Content-Type: application/json' \
  -d '{"full_name":"ArmonG6/GraphRAG"}'
```

### Boards, and the project key

A board is linked by `(site, board_jira_id)` — the number in the board's URL
(`…/boards/1`) — plus an optional `jira_project_key` (`SCRUM`). The key matters: a board only
reveals its Jira project once the board has been ingested (the Agile API answers for it), so a
project with only the board id cannot include that Jira project's issues in its questions. With
the key stored, it can:

```
project scope: {'repos': ['ArmonG6/GraphRAG'],
                'jira_projects': ['nischalkharel7.atlassian.net/SCRUM']}
```

In the app, a project's board row takes the site, the board id and (optionally) the key, and
shows `board 1 · SCRUM`; a board that is not ingested shows `(not ingested)` instead of a name.

## In the app

The header has a **Projects** button (four tiles). It opens a panel that lists your projects,
creates one, and adds or removes repositories and Jira boards on it — a small, self-contained
screen meant to be replaced rather than grown.

## Not built yet

- Projects are not yet part of the question scope: selecting a project does not filter answers
  (the header's source picker does that).
- No per-project ingestion, no members or roles beyond the single owner.
- The UI uses the existing dialog and chip classes; it deliberately adds no styles.
