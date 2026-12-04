"""Projects over HTTP: the transport, its error mapping, and the store's small guarantees."""

import pytest
from fastapi.testclient import TestClient

from app import api, projects_api, projects_store

PROJECT = {
    "id": 1, "slug": "contrib", "name": "Contribution Intelligence", "description": None,
    "owner_email": "gmf60@pitt.edu", "owner_id": 7, "owner_login": "gavinfehl",
    "created_at": "2026-12-01T10:00:00+00:00", "updated_at": "2026-12-01T10:00:00+00:00",
    "repositories": [{"id": 10, "full_name": "ArmonG6/GraphRAG"}],
    "boards": [{"site": "acme.atlassian.net", "board_jira_id": 1, "name": "SCRUM board",
                "project_key": "SCRUM"}],
}


class FakeCursor:
    """Enough of a cursor for the transport tests: they patch the store, not the SQL."""

    def __init__(self):
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))

    def fetchone(self):
        return (42,)  # the id an INSERT ... RETURNING would give back

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor()

    def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    """The real routes, with the SQL layer replaced: this tests transport, not Postgres."""
    monkeypatch.setattr(projects_api, "_connection", lambda: FakeConn())
    return TestClient(api.app)


def test_listing_projects_returns_what_the_store_gave(client, monkeypatch):
    monkeypatch.setattr(projects_store, "list_projects", lambda cur, owner_email=None: [PROJECT])

    res = client.get("/projects")

    assert res.status_code == 200
    body = res.json()
    assert body[0]["slug"] == "contrib"
    # each repository carries the live job, so a re-ingest is visible while it runs
    assert body[0]["repositories"] == [
        {"id": 10, "full_name": "ArmonG6/GraphRAG", "job": None},
    ]
    assert body[0]["boards"][0]["name"] == "SCRUM board"


def test_one_person_s_projects_can_be_asked_for(client, monkeypatch):
    seen = {}

    def list_projects(cur, owner_email=None):
        seen["owner"] = owner_email
        return []

    monkeypatch.setattr(projects_store, "list_projects", list_projects)

    assert client.get("/projects?owner=gmf60@pitt.edu").status_code == 200
    assert seen["owner"] == "gmf60@pitt.edu"


def test_creating_a_project_answers_201_with_the_project(client, monkeypatch):
    monkeypatch.setattr(projects_store, "create_project", lambda cur, **kw: 1)
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)

    res = client.post("/projects", json={"slug": "contrib", "name": "Contribution Intelligence",
                                         "owner_email": "gmf60@pitt.edu"})

    assert res.status_code == 201
    assert res.json()["slug"] == "contrib"


def test_a_taken_slug_is_a_409_not_a_crash(client, monkeypatch):
    def duplicate(cur, **kwargs):
        raise projects_store.ProjectError('A project with the slug "contrib" already exists.')

    monkeypatch.setattr(projects_store, "create_project", duplicate)

    res = client.post("/projects", json={"slug": "contrib", "name": "x", "owner_email": "a@b.c"})

    assert res.status_code == 409
    assert "already exists" in res.json()["detail"]


def test_adding_a_repository_by_link_starts_its_ingestion(client, monkeypatch):
    """A link in a project is a request for the data: link it, register the source, ingest it."""
    started = []
    linked = []

    class RowCursor(FakeCursor):
        def execute(self, sql, params=None):
            self._last = " ".join(sql.split())

        def fetchone(self):
            return (7,)  # the source id

    class Conn(FakeConn):
        def cursor(self):
            return RowCursor()

    monkeypatch.setattr(projects_api, "_connection", lambda: Conn())
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "add_repository",
                        lambda cur, pid, full_name: linked.append((pid, full_name)))
    monkeypatch.setattr(projects_api.ingestions, "start",
                        lambda source_id, kind, target, enrich=True, since=None:
                        started.append((kind, target, enrich, since)))

    res = client.post("/projects/1/repositories",
                      json={"url": "https://github.com/ArmonG6/GraphRAG"})

    assert res.status_code == 201
    assert linked == [(1, "ArmonG6/GraphRAG")]        # the URL is normalised
    # Summaries and embeddings are what topic search needs, so they are the default.
    assert started == [("github", "ArmonG6/GraphRAG", True, None)]


def test_enriching_can_be_skipped_for_a_quick_look(client, monkeypatch):
    started = []
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "add_repository", lambda cur, pid, name: True)
    monkeypatch.setattr(projects_api.ingestions, "start",
                        lambda source_id, kind, target, enrich=True, since=None: started.append(enrich))

    client.post("/projects/1/repositories?enrich=false", json={"url": "acme/shop"})

    assert started == [False]


def test_a_history_bound_is_passed_on(client, monkeypatch):
    started = []
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "add_repository", lambda cur, pid, name: True)
    monkeypatch.setattr(projects_api.ingestions, "start",
                        lambda source_id, kind, target, enrich=True, since=None:
                        started.append(since))

    client.post("/projects/1/repositories?since=2023-12-02", json={"url": "acme/shop"})
    assert started == ["2023-12-02"]


def test_a_bad_history_bound_is_a_422(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)

    res = client.post("/projects/1/repositories?since=last-year", json={"url": "acme/shop"})

    assert res.status_code == 422


def test_a_link_that_is_not_a_repository_is_a_422(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)

    res = client.post("/projects/1/repositories", json={"url": "not a repo"})

    assert res.status_code == 422


class TransactionConn(FakeConn):
    """Remembers whether its transaction ended with an error, which psycopg2 rolls back."""

    def __init__(self, ended):
        self.ended = ended

    def __exit__(self, exc_type, *exc):
        self.ended.append(exc_type)
        return False


def busy(*args, **kwargs):
    from app.ingest_jobs import Busy

    raise Busy("2 ingestions are already running; wait for one to finish.")


def test_a_repository_is_not_added_while_two_ingestions_run(client, monkeypatch):
    """It used to be linked without its ingestion, and the row only said "not ingested"."""
    ended = []
    monkeypatch.setattr(projects_api, "_connection", lambda: TransactionConn(ended))
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "add_repository", lambda cur, pid, name: True)
    monkeypatch.setattr(projects_api.ingestions, "start", busy)

    res = client.post("/projects/1/repositories", json={"url": "acme/shop"})

    assert res.status_code == 409
    assert res.json()["detail"] == ("2 ingestions are already running; wait for one to finish. "
                                    "acme/shop was not added; add it again then.")
    assert ended[-1] is projects_api.HTTPException  # the link and the source row are rolled back


def test_a_board_is_not_added_while_two_ingestions_run(client, monkeypatch):
    ended = []
    monkeypatch.setattr(projects_api, "_connection", lambda: TransactionConn(ended))
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_api, "validate_jira_project", lambda host, key: "acme.atlassian.net")
    monkeypatch.setattr(projects_store, "add_board", lambda *args, **kwargs: True)
    monkeypatch.setattr(projects_api.ingestions, "start", busy)

    res = client.post("/projects/1/boards",
                      json={"site": "acme.atlassian.net", "board_jira_id": 1, "jira_project_key": "SCRUM"})

    assert res.status_code == 409
    assert "Board 1 (SCRUM) was not added" in res.json()["detail"]
    assert ended[-1] is projects_api.HTTPException


def test_adding_a_repository_that_is_already_being_ingested_is_fine(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "add_repository", lambda cur, pid, name: True)

    def running(*args, **kwargs):
        raise ValueError("acme/shop is already being ingested.")

    monkeypatch.setattr(projects_api.ingestions, "start", running)

    assert client.post("/projects/1/repositories", json={"url": "acme/shop"}).status_code == 201


def test_unlinking_a_repository_keeps_its_data(client, monkeypatch):
    removed = []
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "remove_repository",
                        lambda cur, pid, full_name: removed.append((pid, full_name)) or True)

    res = client.delete("/projects/1/repositories?full_name=ArmonG6/GraphRAG")

    assert res.status_code == 200
    assert removed == [(1, "ArmonG6/GraphRAG")]


def test_an_unknown_project_is_a_404(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: None)
    monkeypatch.setattr(projects_store, "delete_project", lambda cur, pid: False)

    assert client.get("/projects/99").status_code == 404
    assert client.delete("/projects/99").status_code == 404
    assert client.post("/projects/99/boards",
                       json={"site": "a.test", "board_jira_id": 1}).status_code == 404


def test_adding_a_board_checks_the_project_and_starts_its_ingestion(client, monkeypatch):
    """A board is only added if its Jira project exists, and adding it ingests that project."""
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_api, "validate_jira_project", lambda host, key: "acme.atlassian.net")
    started, linked = [], []
    monkeypatch.setattr(projects_store, "add_board",
                        lambda cur, pid, site, board, key=None: linked.append((site, board, key)))
    monkeypatch.setattr(projects_api.ingestions, "start",
                        lambda source_id, kind, target: started.append((kind, target)))

    res = client.post("/projects/1/boards",
                      json={"site": "acme.atlassian.net", "board_jira_id": 1,
                            "jira_project_key": "scrum"})

    assert res.status_code == 201
    assert linked == [("acme.atlassian.net", 1, "SCRUM")]   # the key is normalised
    assert started == [("jira", "acme.atlassian.net/SCRUM")]


def test_a_board_without_its_jira_project_key_is_refused_before_anything_is_stored(client, monkeypatch):
    """Why the panel's "Add an ingested board" list sends the board's key with it."""
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_api, "jira_site_for", lambda host: object())  # a configured site
    touched = []
    monkeypatch.setattr(projects_store, "add_board", lambda *args, **kwargs: touched.append("stored"))
    monkeypatch.setattr(projects_api.ingestions, "start", lambda *args, **kwargs: touched.append("started"))

    res = client.post("/projects/1/boards", json={"site": "acme.atlassian.net", "board_jira_id": 1})

    assert res.status_code == 422
    assert "needs its Jira project key" in res.json()["detail"]
    assert touched == []


def test_a_board_whose_project_does_not_exist_is_refused(client, monkeypatch):
    """Otherwise a typo would be stored and the ingestion would "succeed" with nothing."""
    from fastapi import HTTPException

    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)

    def missing(host, key):
        raise HTTPException(status_code=422, detail=f"Jira project {key} was not found on {host}.")

    monkeypatch.setattr(projects_api, "validate_jira_project", missing)

    res = client.post("/projects/1/boards",
                      json={"site": "acme.atlassian.net", "board_jira_id": 1,
                            "jira_project_key": "NOPE"})

    assert res.status_code == 422
    assert "was not found" in res.json()["detail"]


def test_deleting_a_project_answers_204(client, monkeypatch):
    monkeypatch.setattr(projects_store, "delete_project", lambda cur, pid: True)

    assert client.delete("/projects/1").status_code == 204


def test_the_database_being_down_is_a_503_with_what_to_start(monkeypatch):
    def refuse():
        raise projects_api.HTTPException(status_code=503, detail=projects_api.UNAVAILABLE)

    monkeypatch.setattr(projects_api, "_connection", refuse)

    res = TestClient(api.app).get("/projects")

    assert res.status_code == 503
    assert "PG_DSN" in res.json()["detail"]
    assert "setup_db" not in res.json()["detail"]  # it wipes the GitHub data


# --- asking about a project -------------------------------------------------------------

def test_a_question_about_a_project_covers_its_repositories(client, monkeypatch):
    monkeypatch.setattr(projects_store, "project_scope",
                        lambda cur, pid: {"repos": ["acme/shop"], "jira_projects": []})

    scope = api.to_scope(None, 1)

    assert scope.repos == ("acme/shop",)


def test_a_question_about_a_deleted_project_is_the_404_the_app_recognises(client, monkeypatch):
    monkeypatch.setattr(projects_store, "project_scope", lambda cur, pid: None)

    with pytest.raises(projects_api.HTTPException) as caught:
        api.to_scope(None, 99)

    assert caught.value.status_code == 404
    # isMissingProject() in frontend/src/api/client.ts matches on this, and then the app goes
    # back to all sources instead of failing every question
    assert caught.value.detail.startswith("No project with id")


EMPTY = {"name": "Demo", "repos": [], "jira_projects": []}


def test_a_question_about_an_empty_project_is_refused_not_answered_from_everything(client, monkeypatch):
    # An empty scope means "everything" to retrieval, which is not what the project says.
    monkeypatch.setattr(projects_store, "project_scope", lambda cur, pid: EMPTY)

    with pytest.raises(projects_api.HTTPException) as caught:
        api.to_scope(None, 1)

    assert caught.value.status_code == 422
    assert caught.value.detail.startswith("Demo has nothing to answer from yet")
    assert "All sources" in caught.value.detail


def test_an_empty_project_never_reaches_the_model(client, monkeypatch):
    monkeypatch.setattr(projects_store, "project_scope", lambda cur, pid: EMPTY)
    monkeypatch.setattr(api, "chat_model", lambda: object())
    asked = []
    monkeypatch.setattr(api, "answer_question", lambda *args, **kwargs: asked.append(args))
    monkeypatch.setattr(api, "stream_question", lambda *args, **kwargs: asked.append(args) or iter(()))

    for path in ("/chat", "/chat/stream"):
        res = client.post(path, json={"question": "Who knows the checker?", "history": [], "project": 1})
        assert res.status_code == 422, path
        assert "has nothing to answer from yet" in res.json()["detail"]
    assert asked == []


# --- a database set up before projects -------------------------------------------------

class SchemaDatabase:
    """A connection to a database that has the projects tables, or does not."""

    def __init__(self, has_tables):
        self.has_tables = has_tables
        self.statements = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.statements.append(sql)

    def fetchone(self):
        return ("exists" if self.has_tables else None,)  # what to_regclass gives

    def close(self):
        self.closed = True


def test_missing_projects_tables_are_created_from_projects_sql():
    db = SchemaDatabase(has_tables=False)

    assert projects_store.ensure_schema(db) is True

    lock = next(i for i, sql in enumerate(db.statements) if "pg_advisory_xact_lock" in sql)
    assert db.statements[-1] == projects_store.SCHEMA_FILE.read_text(encoding="utf-8")
    assert lock < len(db.statements) - 1  # locked before creating, so two first requests can't race


def test_existing_projects_tables_are_left_alone():
    db = SchemaDatabase(has_tables=True)

    assert projects_store.ensure_schema(db) is False
    assert not [sql for sql in db.statements if "CREATE" in sql]


def test_a_missing_sources_table_is_created_under_the_same_kind_of_lock():
    # Found by loading the panel on such a database: its two first requests both created
    # public.sources, and one failed on the duplicate.
    from ingestion import sources

    db = SchemaDatabase(has_tables=False)

    assert sources.ensure_schema(db) is True

    lock = next(i for i, sql in enumerate(db.statements) if "pg_advisory_xact_lock" in sql)
    assert db.statements[-1] == sources.SCHEMA_FILE.read_text(encoding="utf-8")
    assert lock < len(db.statements) - 1


def test_every_projects_request_gets_the_tables_it_needs(monkeypatch):
    from ingestion import sources

    db, ensured = SchemaDatabase(has_tables=True), []
    monkeypatch.setattr(sources, "connect", lambda: db)
    monkeypatch.setattr(sources, "ensure_schema", lambda conn: ensured.append("sources"))
    monkeypatch.setattr(projects_store, "ensure_schema", lambda conn: ensured.append("projects"))

    assert projects_api._connection() is db
    # the project query joins public.sources too, so both are made sure of
    assert ensured == ["sources", "projects"]


def test_a_failure_making_the_tables_closes_the_connection(monkeypatch):
    from ingestion import sources

    def broken(conn):
        raise RuntimeError("permission denied for schema public")

    db = SchemaDatabase(has_tables=False)
    monkeypatch.setattr(sources, "connect", lambda: db)
    monkeypatch.setattr(sources, "ensure_schema", lambda conn: False)
    monkeypatch.setattr(projects_store, "ensure_schema", broken)

    with pytest.raises(RuntimeError):
        projects_api._connection()
    assert db.closed


# --- the store's own guarantees -----------------------------------------------------

class RecordingCursor:
    def __init__(self, existing=None, rowcount=1):
        self.calls = []
        self.existing = existing
        self.rowcount = rowcount

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.existing

    def fetchall(self):
        return []


def test_a_project_needs_an_owner_and_a_slug():
    cur = RecordingCursor()
    for kwargs in ({"owner_email": "", "slug": "x", "name": "X"},
                   {"owner_email": "a@b.c", "slug": " ", "name": "X"}):
        with pytest.raises(projects_store.ProjectError):
            projects_store.create_project(cur, **kwargs)


def test_a_duplicate_slug_is_refused_before_the_insert():
    cur = RecordingCursor(existing=(1,))

    with pytest.raises(projects_store.ProjectError):
        projects_store.create_project(cur, owner_email="a@b.c", slug="taken", name="X")

    assert not [call for call in cur.calls if call[0].startswith("INSERT")]


def test_rows_become_dicts_whatever_the_cursor_returns():
    class Described(RecordingCursor):
        description = [("id",), ("slug",)]

        def fetchall(self):
            return [(1, "contrib")]

    assert projects_store._rows(Described()) == [{"id": 1, "slug": "contrib"}]


def test_the_browser_s_may_delete_a_project_link():
    """A preflight the API refuses reads as "the backend is not reachable" in the UI."""
    res = TestClient(api.app).options(
        "/projects/1/repositories",
        headers={"Origin": "http://localhost:5173",
                 "Access-Control-Request-Method": "DELETE"},
    )

    assert res.status_code == 200
    allowed = res.headers["access-control-allow-methods"]
    for method in ("GET", "POST", "PATCH", "DELETE"):
        assert method in allowed


def test_a_running_job_reports_its_last_line(client, monkeypatch):
    """A first ingest takes minutes; the row needs a sign of life beyond "ingesting…"."""
    from app.jobs import ingestions

    class Job:
        status = "running"
        started_at = "2026-12-02T10:00:00+00:00"
        step = "python ingestion/run.py --repo a/b"
        lines = ["$ python ingestion/run.py --repo a/b", "Repository id 7 stored", "  ...25 commits"]

    monkeypatch.setattr(ingestions, "get", lambda source_id: Job())
    monkeypatch.setattr(projects_store, "list_projects",
                        lambda cur, owner_email=None: [{**PROJECT,
                                                        "repositories": [{"full_name": "a/b",
                                                                          "ingested": False,
                                                                          "source_id": 5}]}])

    repo = client.get("/projects").json()[0]["repositories"][0]

    assert repo["job"] == {"status": "running", "started_at": "2026-12-02T10:00:00+00:00",
                           "step": "python ingestion/run.py --repo a/b",
                           "line": "  ...25 commits"}


def test_a_repository_that_is_already_added_can_be_enriched_later(client, monkeypatch):
    """Enrichment is independent of the ingest, so it can run any time afterwards."""
    started = []

    class SourceCursor(FakeCursor):
        def fetchone(self):
            return (12,)  # the source row for that repository

    class Conn(FakeConn):
        def cursor(self):
            return SourceCursor()

    monkeypatch.setattr(projects_api, "_connection", lambda: Conn())
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_api.ingestions, "start",
                        lambda source_id, kind, target, **kwargs:
                        started.append((source_id, kind, target, kwargs)))

    res = client.post("/projects/1/repositories/enrich?full_name=ArmonG6/GraphRAG")

    assert res.status_code == 202
    assert started == [(12, "github", "ArmonG6/GraphRAG", {"enrich_only": True})]


def test_enriching_something_that_was_never_added_is_a_422(client, monkeypatch):
    class EmptyCursor(FakeCursor):
        def fetchone(self):
            return None

    class Conn(FakeConn):
        def cursor(self):
            return EmptyCursor()

    monkeypatch.setattr(projects_api, "_connection", lambda: Conn())
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)

    res = client.post("/projects/1/repositories/enrich?full_name=nobody/nothing")

    assert res.status_code == 422
