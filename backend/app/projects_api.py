"""HTTP for projects: a thin transport over app/projects_store.py.

Everything here is plumbing: parse the request, call the store, turn a ProjectError into a
4xx. The SQL lives in projects_store.py and the schema in ingestion/projects.sql, so either
can be replaced without touching this file — and this file can be replaced without touching
the UI, which only sees the JSON below.

    GET    /projects                       every project, with its repositories and boards
    GET    /projects?owner=you@example.com only one person's projects
    POST   /projects                       {slug, name, owner_email, description?}
    GET    /projects/{id}
    PATCH  /projects/{id}                  {name?, description?}
    DELETE /projects/{id}                  the project and its links, not the data
    POST   /projects/{id}/repositories     {url}   a GitHub link or owner/name: it is linked
                                                  and its ingestion starts (?enrich=, ?since=)
    POST   /projects/{id}/repositories/enrich?full_name=owner/name   summaries still missing
    DELETE /projects/{id}/repositories?full_name=owner/name
    POST   /projects/{id}/boards           {site, board_jira_id, jira_project_key}   the key is
                                                  checked with Jira, then the project is ingested
    DELETE /projects/{id}/boards/{site}/{board_jira_id}
    GET    /projects/available-sources     what can be added: repos and ingested boards

An add whose ingestion cannot start because two are running is a 409, and nothing is stored.
The tables are created on first use (projects.sql only adds what is missing).
"""

import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import projects_store
from app.ingest_jobs import Busy
from app.jobs import ingestions

log = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])

# Not setup_db.py: the tables are created here when missing, and setup_db.py wipes the data.
UNAVAILABLE = "The database is not reachable. Start Postgres and check PG_DSN in backend/.env."


class Project(BaseModel):
    """A project and its contents, as the UI reads it."""

    id: int
    slug: str
    name: str
    description: str | None = None
    owner_email: str
    owner_id: int | None = Field(default=None, description="Their GitHub account (users.id), when known.")
    owner_login: str | None = None
    created_at: datetime
    updated_at: datetime
    repositories: list[dict] = Field(default_factory=list, description='[{id, full_name}]')
    boards: list[dict] = Field(default_factory=list,
                               description='[{site, board_jira_id, name, project_key}]')


class ProjectCreate(BaseModel):
    slug: str = Field(min_length=1, description="Short handle: URLs, the picker, the CLI.")
    name: str = Field(min_length=1)
    owner_email: str = Field(min_length=3, description="The signed-in user.")
    description: str | None = None


class ProjectUpdate(BaseModel):
    name: str | None = None
    description: str | None = None


class RepositoryAdd(BaseModel):
    url: str = Field(description='A GitHub link or "owner/name". Ingestion starts if needed.')


class BoardAdd(BaseModel):
    site: str = Field(description='The Jira host, e.g. "acme.atlassian.net".')
    board_jira_id: int
    jira_project_key: str | None = Field(
        default=None,
        description='The board\'s Jira project ("SCRUM"). Optional; with it, the project\'s '
                    "questions cover that Jira project before the board has been ingested.",
    )


def jira_site_for(host: str):
    """
    The configured Jira site behind a host ("acme.atlassian.net"), or a 422 explaining how to
    configure it. A board cannot be ingested without that site's credentials.
    """
    from ingestion import sources

    try:
        site = sources.find_site(sources.jira_sites_from_env(), host)
    except sources.SourceConfigError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if site is None:
        raise HTTPException(
            status_code=422,
            detail=f"{host} is not a configured Jira site. Add JIRA_SITES and JIRA_<SITE>_* "
                   "to backend/.env.",
        )
    return site


def validate_jira_project(host: str, key: str) -> str:
    """
    Check that the Jira project exists on that site, and return the site's host.

    Without this a typo would be stored and the ingestion would "succeed" with nothing, which
    is how a project ends up pointing at nothing. 404 becomes 422; a permission or auth problem
    is passed on as the reason.
    """
    from ingestion.jira_ingest import JiraClient, JiraError

    site = jira_site_for(host)
    key = (key or "").strip().upper()
    if not key:
        raise HTTPException(
            status_code=422,
            detail="A board needs its Jira project key (for example SCRUM), so its issues can "
                   "be ingested.",
        )
    client = JiraClient(site.base_url, site.email, site.api_token)
    try:
        client.project(key)
    except JiraError as error:
        if error.status == 404:
            raise HTTPException(
                status_code=422,
                detail=f"Jira project {key} was not found on {site.host}. Check the key, and "
                       "that this account can see the project.",
            ) from error
        raise HTTPException(
            status_code=502,
            detail=f"Jira answered {error.status} for {site.host}/{key}: {error}",
        ) from error
    return site.host


def _connection():
    """
    A connection to the same database the sources registry uses, with the tables a project
    needs: its own, and public.sources, which the project query joins for each item's status.
    Both files only add what is missing.
    """
    from ingestion import sources

    try:
        conn = sources.connect()
    except Exception as error:  # noqa: BLE001 - the UI shows this, the log keeps the detail
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from error
    try:
        if sources.ensure_schema(conn):
            log.info("Created public.sources from sources.sql")
        if projects_store.ensure_schema(conn):
            log.info("Created the projects tables from projects.sql")
    except Exception:
        conn.close()
        raise
    return conn


def _run(call):
    """Open a connection, run `call(cursor)` in one transaction, and return its result."""
    conn = _connection()
    try:
        with conn, conn.cursor() as cur:
            return call(cur)
    finally:
        conn.close()


def _not_added(error: Busy, what: str) -> HTTPException:
    """
    A 409 for an add whose ingestion could not start. Raised inside the transaction, so the
    link and the source row are rolled back: linked without its ingestion, the row would only
    say "not ingested", and nothing would ever start it.
    """
    return HTTPException(status_code=409, detail=f"{error} {what} was not added; add it again then.")


def _with_jobs(project: Project) -> Project:
    """
    Attach the ingestion job that is running right now, if any, to each repository and board.

    `ingested` means the last run finished; a re-run has started but the rows still say
    "ingested", so without this the panel would look idle while work is happening. The job's
    last log line is included because a first ingest spends minutes cloning and walking
    commits, and "ingesting…" alone gives no sign of life.
    """
    for item in [*project.repositories, *project.boards]:
        job = ingestions.get(item["source_id"]) if item.get("source_id") else None
        item["job"] = None if job is None else {
            "status": job.status,
            "started_at": job.started_at,
            "step": job.step,
            "line": next((line for line in reversed(list(job.lines)) if line.strip()), None),
        }
    return project


def _projects(cur, owner=None):
    return [_with_jobs(Project(**row)) for row in projects_store.list_projects(cur, owner_email=owner)]


def _project(cur, project_id):
    row = projects_store.get_project(cur, project_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No project with id {project_id}.")
    return _with_jobs(Project(**row))


@router.get("", response_model=list[Project])
def list_projects(owner: str | None = None) -> list[Project]:
    """Every project (or one person's), each with the repositories and boards it holds."""
    return _run(lambda cur: _projects(cur, owner))


@router.get("/available-sources")
def available_sources() -> dict:
    """What a project can be filled with right now: ingested repositories and Jira boards."""
    return _run(projects_store.available_sources)


@router.post("", response_model=Project, status_code=201)
def create_project(request: ProjectCreate) -> Project:
    def create(cur):
        try:
            project_id = projects_store.create_project(
                cur, owner_email=request.owner_email, slug=request.slug, name=request.name,
                description=request.description,
            )
        except projects_store.ProjectError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return _project(cur, project_id)

    return _run(create)


@router.get("/{project_id}", response_model=Project)
def get_project(project_id: int) -> Project:
    return _run(lambda cur: _project(cur, project_id))


@router.patch("/{project_id}", response_model=Project)
def update_project(project_id: int, request: ProjectUpdate) -> Project:
    def update(cur):
        _project(cur, project_id)  # 404 before anything is written
        projects_store.update_project(cur, project_id, name=request.name,
                                      description=request.description)
        return _project(cur, project_id)

    return _run(update)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: int) -> None:
    def delete(cur):
        if not projects_store.delete_project(cur, project_id):
            raise HTTPException(status_code=404, detail=f"No project with id {project_id}.")

    _run(delete)


@router.post("/{project_id}/repositories", response_model=Project, status_code=201)
def add_repository(project_id: int, request: RepositoryAdd, enrich: bool = True,
                   since: str | None = None) -> Project:
    """
    Put a repository in a project and start ingesting it.

    The link is the name, so it works before the repository exists in the database. The run
    is the same one the sources screen starts; poll GET /projects (or /ingest) and the
    repository's `ingested`, `last_synced_at` and `last_error` say how it went.

    `enrich=true` (the default) also writes an LLM summary per commit and pull request and
    embeds them, which is what topic search needs — at the cost of one model call per item.
    Pass `enrich=false` for a quick look at a repository you do not intend to ask about.

    `since=YYYY-MM-DD` bounds how far back the ingestion goes. A repository with tens of
    thousands of commits is not a demo target, so the UI sends a date three years back.
    """
    from ingestion import sources

    if since:
        from datetime import date

        try:
            date.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=422, detail="since must be YYYY-MM-DD.")
        since = date.fromisoformat(since).isoformat()

    def add(cur):
        _project(cur, project_id)
        try:
            full_name = sources.github_id(request.url)
        except sources.SourceConfigError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        projects_store.add_repository(cur, project_id, full_name)
        # Register the source and start filling it; a link is a request for the data.
        cur.execute(
            """
            INSERT INTO sources (kind, external_id, label)
            VALUES ('github', %s, %s)
            ON CONFLICT (kind, external_id) DO UPDATE SET label = EXCLUDED.label
            RETURNING id
            """,
            (full_name, full_name),
        )
        source_id = cur.fetchone()[0]
        try:
            ingestions.start(source_id, "github", full_name, enrich=enrich, since=since)
        except Busy as error:
            raise _not_added(error, full_name) from error
        except ValueError:
            pass  # already being ingested: the poll reports that one
        return _project(cur, project_id)

    return _run(add)


@router.post("/{project_id}/repositories/enrich", response_model=Project, status_code=202)
def enrich_repository(project_id: int, full_name: str) -> Project:
    """
    Write the summaries and vectors a repository is missing, without re-ingesting it.

    Enrichment is idempotent and independent of the ingest: it fills the rows that have no
    summary yet, so it can run at any time and resume where it stopped. `enrich.py` works
    through every commit still waiting, across repositories.
    """
    from ingestion import sources

    started = {}

    def start(cur):
        _project(cur, project_id)
        cur.execute(
            "SELECT id FROM sources WHERE kind = 'github' AND lower(external_id) = lower(%s)",
            (full_name,),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(
                status_code=422,
                detail=f"{full_name} is not a source yet; add it to the project first.",
            )
        try:
            ingestions.start(row[0], "github", sources.github_id(full_name), enrich_only=True)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        started["id"] = row[0]
        return _project(cur, project_id)

    return _run(start)


@router.delete("/{project_id}/repositories", response_model=Project)
def remove_repository(project_id: int, full_name: str) -> Project:
    """Unlink a repository. Its ingested data is left alone."""
    def remove(cur):
        _project(cur, project_id)
        projects_store.remove_repository(cur, project_id, full_name)
        return _project(cur, project_id)

    return _run(remove)


@router.post("/{project_id}/boards", response_model=Project, status_code=201)
def add_board(project_id: int, request: BoardAdd) -> Project:
    """
    Add a Jira board to a project and ingest its Jira project.

    The board has to resolve to a Jira project that exists — a key that does not is refused
    with 422 rather than stored, so a project never points at nothing. The ingestion is the
    same one the sources screen runs (issues, comments, changelog, and the board's sprints).
    """
    from ingestion import sources

    _run(lambda cur: _project(cur, project_id))  # 404 before anything else
    host = validate_jira_project(request.site, request.jira_project_key or "")
    key = (request.jira_project_key or "").strip().upper()

    def add(cur):
        projects_store.add_board(cur, project_id, host, request.board_jira_id, key)
        external_id = sources.jira_id(host, key)
        cur.execute(
            """
            INSERT INTO sources (kind, external_id, site, project_key, label)
            VALUES ('jira', %s, %s, %s, %s)
            ON CONFLICT (kind, external_id) DO UPDATE SET label = EXCLUDED.label
            RETURNING id
            """,
            (external_id, host, key, f"{key} ({host})"),
        )
        source_id = cur.fetchone()[0]
        try:
            ingestions.start(source_id, "jira", external_id)
        except Busy as error:
            raise _not_added(error, f"Board {request.board_jira_id} ({key})") from error
        except ValueError:
            pass  # already being ingested: the poll reports that one
        return _project(cur, project_id)

    return _run(add)


@router.delete("/{project_id}/boards/{site}/{board_jira_id}", response_model=Project)
def remove_board(project_id: int, site: str, board_jira_id: int) -> Project:
    def remove(cur):
        _project(cur, project_id)
        projects_store.remove_board(cur, project_id, site, board_jira_id)
        return _project(cur, project_id)

    return _run(remove)
