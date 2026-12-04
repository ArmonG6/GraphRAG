"""HTTP API for the frontend: POST /chat runs one question through the pipeline.

The request and response shapes mirror frontend/src/api/types.ts (ChatRequest,
ChatResponse). Keep the two in sync: if a field changes here, change it there.

Run (from backend/):
    uvicorn app.api:app --reload --port 8000 --env-file .env

Then start the frontend with VITE_USE_MOCK=false in frontend/.env.local. Each question's
steps are logged to this terminal; LOG_LEVEL in backend/.env sets how much.
"""

import json
import logging
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TextIO

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app import auth
from app.llm.chain import PipelineState, answer_question, evidence_for
from app.llm.context_assembly import Citation, PathEdge, PathNode
from app.llm.evidence import Evidence
from app.llm.llm_provider import FakeChatModel, ModelUnavailable, get_chat_model
from app.llm.progress import stream_question
from app.jobs import ingestions
from app.projects_api import router as projects_router
from app.llm.prompts.followup_rewriter import Turn

log = logging.getLogger(__name__)

# The Vite dev server. Override with a comma-separated list, e.g. for a deployed frontend.
CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")


class ChatTurn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class Selection(BaseModel):
    """The sources selected in the app's header: what the answer may come from.

    Empty (or absent) means every source, which is how the app behaved before the picker.
    A Jira project is "<site host>/<PROJECTKEY>", e.g. "acme.atlassian.net/SCRUM".
    """

    repos: list[str] = Field(default_factory=list, description='Repositories, "owner/name".')
    jira_projects: list[str] = Field(default_factory=list, description='Jira projects, "<site>/<KEY>".')


class ChatRequest(BaseModel):
    question: str = Field(min_length=1)
    history: list[ChatTurn] = Field(
        default_factory=list,
        description="Earlier turns, oldest first. A follow-up question is rewritten from the last few to stand on its own.",
    )
    selection: Selection | None = Field(
        default=None,
        description="Sources selected in the app. Without it the answer may use everything in the graph.",
    )
    project: int | None = Field(
        default=None,
        description="A project (projects.sql) to answer from: its repositories and Jira boards. "
                    "Outranks `selection`.",
    )


class ChatResponse(BaseModel):
    answer: str
    citations: dict[str, Citation] = Field(default_factory=dict, description="Tag (without brackets) -> Citation.")
    nodes: list[PathNode] = Field(default_factory=list)
    edges: list[PathEdge] = Field(default_factory=list)
    omitted: dict[str, int] = Field(default_factory=dict, description="Items cut per section, e.g. {'commits': 4}.")
    evidence: Evidence = Field(description="Every lookup made for the question, so each citation can be traced to one.")
    understood_as: str | None = Field(
        default=None,
        description="A follow-up rewritten to stand on its own, as the answer read it; null when it was answered as asked.",
    )


STEP_LOG = "pipeline-steps"


def configure_step_log(level_name: str | None = None, stream: TextIO | None = None) -> logging.Handler:
    """Print the pipeline's step-by-step log (app.*, retrieval.*) to this terminal.

    LOG_LEVEL picks how much: INFO (default) shows each step, DEBUG adds the full text the
    LLM reads and writes, WARNING keeps only problems.
    """
    level = logging.getLevelName((level_name or os.environ.get("LOG_LEVEL") or "INFO").upper())
    if not isinstance(level, int):
        level = logging.INFO
    handler = logging.StreamHandler(stream)
    handler.set_name(STEP_LOG)
    handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    for name in ("app", "retrieval"):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        if not any(h.get_name() == STEP_LOG for h in logger.handlers):
            logger.addHandler(handler)
    return handler


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_step_log()
    yield


app = FastAPI(title="GraphRAG expertise API", lifespan=lifespan)
app.include_router(projects_router)
# Every method the UI uses: GET for the lists, POST for a question or an ingestion, PATCH for
# selecting a source, DELETE for removing a source or unlinking a repository from a project.
# A missing method here fails at the browser's preflight, which surfaces as "unreachable".
app.add_middleware(
    CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.get("/health")
def health() -> dict[str, str]:
    try:
        chat_model()
        model = "configured"
    except HTTPException:
        model = "none"
    return {"status": "ok", "model": model}


# --- Sources: the repositories and Jira projects the app knows about --------------------

class Source(BaseModel):
    """One row of public.sources (ingestion/sources.sql)."""

    id: int
    kind: str = Field(description='"github" or "jira".')
    external_id: str = Field(description='"owner/name" for a repository, "<site>/<KEY>" for a Jira project.')
    label: str | None = None
    site: str | None = None
    project_key: str | None = None
    selected: bool = Field(description="Answered from; unselected sources are kept but ignored.")
    last_synced_at: datetime | None = None
    last_error: str | None = None


class SourcesResponse(BaseModel):
    available: bool = Field(description="False when the registry cannot be read; the app keeps its own list.")
    sources: list[Source] = Field(default_factory=list)
    error: str | None = None


class SourceCreate(BaseModel):
    kind: str = Field(pattern="^(github|jira)$")
    external_id: str | None = Field(default=None, description='A repository: "owner/name" or its GitHub URL.')
    site: str | None = Field(default=None, description="A Jira project's site host, e.g. acme.atlassian.net.")
    project_key: str | None = None


class SourceUpdate(BaseModel):
    selected: bool


class IngestJob(BaseModel):
    """One ingestion run started from the app (app/ingest_jobs.py)."""

    source_id: int
    kind: str
    target: str
    status: str = Field(description="queued, running, succeeded or failed.")
    started_at: str
    finished_at: str | None = None
    error: str | None = None
    log: list[str] = Field(default_factory=list, description="The last lines the ingestion printed.")


class JobsResponse(BaseModel):
    available: bool = Field(description="False when the registry cannot be read.")
    jobs: list[IngestJob] = Field(default_factory=list)


# Not setup_db.py: public.sources is created on first use, and setup_db.py wipes the data.
UNAVAILABLE = ("The sources registry is not reachable. Start Postgres and check PG_DSN in "
               "backend/.env.")

# ingestions: the one runner for this process; see app/jobs.py.


def _registry():
    """(connection, ingestion.sources module), or a 503 explaining what to start."""
    from ingestion import sources

    try:
        conn = sources.connect()
    except Exception as error:
        log.warning("Sources registry unavailable: %s", error)
        raise HTTPException(status_code=503, detail=UNAVAILABLE)
    try:
        if sources.ensure_schema(conn):
            log.info("Created public.sources from sources.sql")
        return conn, sources
    except Exception:
        conn.close()
        raise


@app.get("/sources", response_model=SourcesResponse)
def get_sources(selected: bool | None = None) -> SourcesResponse:
    """Every repository and Jira project in the registry, oldest first."""
    try:
        conn, sources = _registry()
    except HTTPException as error:
        return SourcesResponse(available=False, error=error.detail)
    try:
        with conn.cursor() as cur:
            rows = sources.list_sources(cur, selected=selected)
        return SourcesResponse(available=True, sources=[Source(**row) for row in rows])
    finally:
        conn.close()


@app.post("/sources", response_model=Source, status_code=201)
def add_source(request: SourceCreate) -> Source:
    """Register a repository or a Jira project. Ingesting it is a separate step (run.py)."""
    conn, sources = _registry()
    try:
        with conn.cursor() as cur:
            if request.kind == sources.GITHUB:
                if not request.external_id:
                    raise HTTPException(status_code=422, detail='A repository needs external_id "owner/name".')
                try:
                    external_id = sources.github_id(request.external_id)
                except sources.SourceConfigError as error:
                    raise HTTPException(status_code=422, detail=str(error))
                source_id = sources.upsert_source(cur, sources.GITHUB, external_id, label=external_id)
            else:
                if not request.site or not request.project_key:
                    raise HTTPException(status_code=422,
                                        detail="A Jira project needs site and project_key.")
                host = sources.site_host(request.site)
                external_id = sources.jira_id(host, request.project_key)
                source_id = sources.upsert_source(
                    cur, sources.JIRA, external_id, label=f"{request.project_key.upper()} ({host})",
                    site=host, project_key=request.project_key.upper(),
                )
            conn.commit()
            row = next(s for s in sources.list_sources(cur) if s["id"] == source_id)
        return Source(**row)
    finally:
        conn.close()


@app.patch("/sources/{source_id}", response_model=Source)
def update_source(source_id: int, request: SourceUpdate) -> Source:
    """Select or deselect a source: questions are answered only from the selected ones."""
    conn, sources = _registry()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE sources SET selected = %s WHERE id = %s RETURNING id",
                        (request.selected, source_id))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail=f"No source with id {source_id}.")
            conn.commit()
            row = next(s for s in sources.list_sources(cur) if s["id"] == source_id)
        return Source(**row)
    finally:
        conn.close()


# --- Accounts: local username and password (app/auth.py) -------------------------------

class AccountUser(BaseModel):
    id: int
    username: str
    display_name: str


class RegisterRequest(BaseModel):
    username: str
    password: str
    display_name: str | None = Field(default=None, max_length=80, description="Defaults to the username.")


class LoginRequest(BaseModel):
    username: str
    password: str


class AccountResponse(BaseModel):
    token: str = Field(description="Send as 'Authorization: Bearer <token>'. Valid for 14 days.")
    user: AccountUser


def _accounts():
    """A rag_db connection for the account routes, or a 503 when it cannot be reached. Creates the users tables if missing."""
    conn, _sources = _registry()
    try:
        auth.ensure_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


@app.post("/auth/register", response_model=AccountResponse, status_code=201)
def register(request: RegisterRequest) -> AccountResponse:
    try:
        username = auth.normalize_username(request.username)
        auth.check_password(request.password)
    except auth.AuthError as error:
        raise HTTPException(status_code=422, detail=str(error))
    conn = _accounts()
    try:
        with conn.cursor() as cur:
            try:
                user = auth.create_user(cur, username, request.password,
                                        (request.display_name or "").strip() or username)
            except auth.UsernameTaken:
                raise HTTPException(status_code=409, detail="That username is taken.")
            token = auth.open_session(cur, user["id"])
        conn.commit()
    finally:
        conn.close()
    return AccountResponse(token=token, user=AccountUser(**user))


@app.post("/auth/login", response_model=AccountResponse)
def login(request: LoginRequest) -> AccountResponse:
    conn = _accounts()
    try:
        with conn.cursor() as cur:
            user = auth.authenticate(cur, request.username, request.password)
            if user is None:
                raise HTTPException(status_code=401, detail="Wrong username or password.")
            token = auth.open_session(cur, user["id"])
        conn.commit()
    finally:
        conn.close()
    return AccountResponse(token=token, user=AccountUser(**user))


@app.post("/auth/logout", status_code=204)
def logout(authorization: str | None = Header(default=None)) -> Response:
    token = auth.token_from_header(authorization)
    if token is not None:
        conn = _accounts()
        try:
            with conn.cursor() as cur:
                auth.close_session(cur, token)
            conn.commit()
        finally:
            conn.close()
    return Response(status_code=204)


FAILED_DETAIL = "The answer could not be generated. Check the backend logs."

# Without a key the pipeline runs on the scripted fake model, which has nothing to say:
# answering anyway would look like the app had read the data and found nothing true.
NO_MODEL = (
    "No language model is configured, so questions cannot be answered yet. Set "
    "LLM_PROVIDER=openrouter and LLM_API_KEY (an OpenRouter key) in backend/.env, then "
    "restart the API. Ingested data and the graph are read either way."
)


def chat_model():
    """The model for a request, or a 503 saying that no model is configured."""
    llm = get_chat_model()
    if isinstance(llm, FakeChatModel) and not llm.responses:
        raise HTTPException(status_code=503, detail=NO_MODEL)
    return llm


def to_response(state: PipelineState) -> ChatResponse:
    """The pipeline's final state, in the shape the frontend reads (frontend/src/api/types.ts)."""
    answer = state["answer"]
    context = state.get("context")  # absent when the question was refused before retrieval
    return ChatResponse(
        answer=answer.text,
        citations={c.label: c for c in answer.citations},
        nodes=answer.nodes,
        edges=answer.edges,
        omitted=context.omitted if context else {},
        evidence=evidence_for(state),
        understood_as=state["question"] if "asked" in state else None,
    )


@app.post("/chat")
def chat(request: ChatRequest) -> ChatResponse:
    try:
        history = [Turn(turn.role, turn.content) for turn in request.history]
        state = answer_question(request.question, chat_model(), history=history,
                                scope=to_scope(request.selection, request.project))
    except HTTPException:
        raise  # no model configured: 503, not "the answer could not be generated"
    except ModelUnavailable as error:
        # The model could not be called (key, credit, network): say which, not "unsupported".
        log.warning("Model unavailable for question %r: %s", request.question, error.__cause__)
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception:
        log.exception("Pipeline failed for question %r", request.question)
        raise HTTPException(status_code=502, detail=FAILED_DETAIL)
    return to_response(state)


def project_scope(project_id: int):
    """
    A project's repositories and Jira projects, as the retrieval Scope. 404 for an unknown
    project, 422 for one with nothing in it yet.
    """
    from app import projects_api, projects_store
    from retrieval.scope import Scope

    # The projects connection, not the registry's: it also creates the projects tables when
    # missing, so an unknown project is always this 404 rather than a missing-table 500.
    conn = projects_api._connection()
    try:
        with conn, conn.cursor() as cur:
            resolved = projects_store.project_scope(cur, project_id)
    finally:
        conn.close()
    if resolved is None:
        raise HTTPException(status_code=404, detail=f"No project with id {project_id}.")
    scope = Scope.from_selection(resolved["repos"], resolved["jira_projects"])
    if scope.is_everything:
        # An empty scope means "everything" to retrieval, so answering would quietly use
        # repositories that are not in the project. Say so instead, before any model call.
        name = resolved.get("name") or "This project"
        raise HTTPException(
            status_code=422,
            detail=f"{name} has nothing to answer from yet. Add a repository, or a Jira board "
                   "with its project key, in Projects, or pick All sources.",
        )
    return scope


def to_scope(selection: Selection | None, project_id: int | None = None):
    """The request's scope: its project if it named one, else its selection, else everything."""
    if project_id is not None:
        return project_scope(project_id)
    if selection is None:
        return None
    from retrieval.scope import Scope

    scope = Scope.from_selection(selection.repos, selection.jira_projects)
    return None if scope.is_everything else scope


def _progress_lines(question: str, history: list[Turn], scope=None) -> Iterator[str]:
    """NDJSON lines: step events as the pipeline runs, then the answer (or an error)."""
    try:
        for event in stream_question(question, chat_model(), history=history, scope=scope):
            if event["type"] == "done":
                event = {"type": "answer", "response": to_response(event["state"]).model_dump(mode="json")}
            yield json.dumps(event) + "\n"
    except ModelUnavailable as error:
        log.warning("Model unavailable for question %r: %s", question, error.__cause__)
        yield json.dumps({"type": "error", "message": str(error)}) + "\n"
    except Exception:
        log.exception("Pipeline failed for question %r", question)
        yield json.dumps({"type": "error", "message": FAILED_DETAIL}) + "\n"


@app.post("/chat/stream")
def chat_stream(request: ChatRequest) -> StreamingResponse:
    """Same answer as /chat, plus live progress: one JSON object per line (NDJSON).

    {"type": "start", "next": ...}, then {"type": "step", "label", "detail", "seconds", "next"}
    per finished step, then {"type": "answer", "response": <ChatResponse>} or
    {"type": "error", "message": ...}. See app/llm/progress.py.
    """
    history = [Turn(turn.role, turn.content) for turn in request.history]
    chat_model()  # 503 before any of the stream is sent
    return StreamingResponse(
        _progress_lines(request.question, history, to_scope(request.selection, request.project)),
                             media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.delete("/sources/{source_id}", status_code=204)
def remove_source(source_id: int) -> None:
    """
    Forget a source: the row in public.sources goes, the ingested data does not. Reload the
    schema (or delete the rows) to drop that too.
    """
    conn, _sources = _registry()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sources WHERE id = %s RETURNING id", (source_id,))
            removed = cur.fetchone()
            conn.commit()
    finally:
        conn.close()
    if removed is None:
        raise HTTPException(status_code=404, detail=f"No source with id {source_id}.")


@app.post("/sources/{source_id}/ingest", response_model=IngestJob, status_code=202)
def start_ingest(source_id: int, enrich: bool = False) -> IngestJob:
    """
    Start filling the database for one source, in the background.

    `enrich=false` (the default) ingests the raw data without calling the LLM; pass
    `?enrich=true` to also summarize every commit, which costs money and takes much longer.
    The graph is refreshed afterwards when Neo4j is configured.
    """
    conn, sources = _registry()
    try:
        with conn.cursor() as cur:
            rows = [row for row in sources.list_sources(cur) if row["id"] == source_id]
    finally:
        conn.close()
    if not rows:
        raise HTTPException(status_code=404, detail=f"No source with id {source_id}.")

    source = rows[0]
    try:
        job = ingestions.start(source["id"], source["kind"], source["external_id"], enrich=enrich)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    log.info("Ingestion of %s started (job on id %s)", source["external_id"], source["id"])
    return IngestJob(**job.as_dict())


@app.get("/ingest", response_model=JobsResponse)
def list_ingests() -> JobsResponse:
    """Everything this API process is ingesting, newest first. Empty after a restart."""
    try:
        _registry()[0].close()
    except HTTPException:
        return JobsResponse(available=False)
    return JobsResponse(available=True, jobs=[IngestJob(**job.as_dict()) for job in ingestions.all()])
