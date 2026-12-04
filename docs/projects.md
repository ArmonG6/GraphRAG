# Projects

A **project** is a workspace one person owns. It holds any number of repositories and any
number of Jira boards, and questions can be asked about one project at a time: its
repositories and the Jira projects of its boards. Adding a repository or a board to a project
starts its ingestion.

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
| UI | `frontend/src/api/projects.ts` + `frontend/src/ProjectsPanel.tsx` + `frontend/src/ProjectPicker.tsx` | you want a different screen. Its styles are the "Projects panel" block in `styles.css`. `App.tsx` keeps the chosen project and sends it with each question. |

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
| `POST /projects/{id}/repositories` | `{url}`: a GitHub link or `owner/name`. Query: `enrich` (default `true`), `since=YYYY-MM-DD` | 201, and its ingestion starts; 422 if it is not a repository; 409 if two ingestions are already running (nothing is added) |
| `POST /projects/{id}/repositories/enrich?full_name=owner/name` | — | 202: writes the summaries and vectors still missing, without ingesting again; 409 if it cannot start |
| `DELETE /projects/{id}/repositories?full_name=owner/name` | — | the updated project; the ingested data stays |
| `POST /projects/{id}/boards` | `{site, board_jira_id, jira_project_key}` | 201, and its Jira project's ingestion starts; 422 without the key or if Jira has no such project; 409 if two ingestions are already running |
| `DELETE /projects/{id}/boards/{site}/{board_jira_id}` | — | the updated project |
| `GET /projects/available-sources` | — | what can be added: ingested repositories and boards (with each board's project key) |

Each repository and board in a project comes with its state: `ingested`, `last_synced_at`,
`last_error`, for a repository `commits` and `summarized`, and `job` while a run is going (its
status, step and latest output line).

```bash
curl -s localhost:8000/projects/available-sources
curl -s -X POST localhost:8000/projects -H 'Content-Type: application/json' \
  -d '{"slug":"contrib","name":"Contribution Intelligence","owner_email":"you@example.com"}'
curl -s -X POST "localhost:8000/projects/1/repositories?since=2023-12-01" \
  -H 'Content-Type: application/json' -d '{"url":"https://github.com/ArmonG6/GraphRAG"}'
```

### Boards, and the project key

A board is linked by `(site, board_jira_id)` — the number in the board's URL
(`…/boards/1`) — plus its `jira_project_key` (`SCRUM`), which the API requires: the key is
checked against Jira before anything is stored, and it is what the ingestion runs on. It also
matters for questions: a board only reveals its Jira project once the board has been ingested
(the Agile API answers for it), so a project with only the board id could not include that Jira
project's issues. With the key stored, it can:

```
project scope: {'repos': ['ArmonG6/GraphRAG'],
                'jira_projects': ['nischalkharel7.atlassian.net/SCRUM']}
```

In the app, a project's board form takes the site, the board id and the key, and shows
`board 1 · SCRUM`; a board that is not ingested shows `(not ingested)` instead of a name. The
"Add an ingested board…" list sends each board's own key. A board with no single Jira project is
listed but disabled, since it can only be added through the form, with the key typed in.

## Asking about a project

`POST /chat` and `POST /chat/stream` take `"project": <id>`. The answer then covers the project's
repositories and the Jira projects of its boards, and nothing else.

| The project | Answer |
|---|---|
| has repositories or boards with a key | answered from those only |
| does not exist (deleted) | 404 `No project with id N.` |
| has nothing in it yet | 422 `<name> has nothing to answer from yet…`, before any model call. An empty scope would otherwise mean "everything". |

All three kinds of lookup keep to the project. Topic searches and name lookups are limited
directly. A question that needs its own graph query (counts, rankings, what-ifs) gets the
project as the query parameters `$repos` and `$jira_projects`, and the query is checked before
it runs: one that reads repository or Jira data without them is refused and sent back to the AI
once. If the second try is refused too, the answer says it couldn't look that up inside the
project, and nothing from outside it is used. One lookup stays global: turning a person's name
in the question into their ID.

In the app, the header's project picker chooses the project, and the choice is remembered in the
browser. A chat keeps the project it was started on, so switching projects starts a new chat. If
the chosen project no longer exists, the picker goes back to "All sources" when the list loads,
and a chat that was about it says so and asks for a new chat.

## Ingestion, and what it costs

Adding a repository ingests it, bounded in the UI to the last three years (`since`). By
default (`enrich=true`, the panel's checkbox) it then writes an LLM summary of every commit and
pull request and embeds them, which is what topic questions search. That is **one model call
per commit and per pull request**, charged to the OpenRouter key in `backend/.env`; untick the
box for a quick look at a repository you will not ask about. With Neo4j configured, the graph
projection and the expertise scores run last.

**Enrich** (the panel's "Summarise N missing") fills in summaries without ingesting again. It works through every commit and pull
request still without a summary, in every repository, not only the one clicked.

At most two ingestions run at once. A third add is refused with a 409 and nothing is stored,
so adding it again later works.

How a run ended is kept on its source (`sources.last_synced_at` and `sources.last_error`)
whichever step failed: the ingest, the summaries, the graph or the scores. The panel shows it as
Failed with the reason under the row, and a later successful run clears it. The runs themselves live
in the API process, so a restart forgets them but not that record.

## In the app

The header has a **Projects** button (four tiles), and the project picker's menu has **Manage
projects**. Both open a panel with your projects on the left and the chosen one on the right:
its repositories and Jira boards, each with its status (Ingested, Ingesting or Summarising with
the time and latest line, or Failed with the reason), and the forms that add more. It opens on
the project picked in the header, and **New project** at the top of the list creates one, which
then opens ready for its repositories. The pencil next to a project's name renames it (its slug stays
the same). Deleting a project, or removing a repository or a board,
asks first. On a phone the panel fills the screen and the list becomes a dropdown.

## Not built yet

- No members or roles beyond the single owner.
- A third ingestion is refused, not queued.
- Projects need the GitHub tables: on a Jira-only database (`setup_db.py --source jira`) the
  project list cannot be read.
