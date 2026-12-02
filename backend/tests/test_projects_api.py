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
    assert body[0]["repositories"] == [{"id": 10, "full_name": "ArmonG6/GraphRAG"}]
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


def test_a_repository_that_is_not_ingested_is_a_422_with_the_reason(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)

    def missing(cur, project_id, full_name):
        raise projects_store.ProjectError(f"{full_name} is not ingested yet, so it cannot be added to a project.")

    monkeypatch.setattr(projects_store, "add_repository", missing)

    res = client.post("/projects/1/repositories", json={"full_name": "nobody/nothing"})

    assert res.status_code == 422
    assert "not ingested" in res.json()["detail"]


def test_an_unknown_project_is_a_404(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: None)
    monkeypatch.setattr(projects_store, "delete_project", lambda cur, pid: False)

    assert client.get("/projects/99").status_code == 404
    assert client.delete("/projects/99").status_code == 404
    assert client.post("/projects/99/boards",
                       json={"site": "a.test", "board_jira_id": 1}).status_code == 404


def test_adding_a_board_returns_the_updated_project(client, monkeypatch):
    monkeypatch.setattr(projects_store, "get_project", lambda cur, pid: PROJECT)
    monkeypatch.setattr(projects_store, "add_board", lambda cur, pid, site, board: True)

    res = client.post("/projects/1/boards", json={"site": "acme.atlassian.net", "board_jira_id": 1})

    assert res.status_code == 201
    assert res.json()["boards"][0]["site"] == "acme.atlassian.net"


def test_deleting_a_project_answers_204(client, monkeypatch):
    monkeypatch.setattr(projects_store, "delete_project", lambda cur, pid: True)

    assert client.delete("/projects/1").status_code == 204


def test_the_database_being_down_is_a_503_with_what_to_start(monkeypatch):
    def refuse():
        raise projects_api.HTTPException(status_code=503, detail=projects_api.UNAVAILABLE)

    monkeypatch.setattr(projects_api, "_connection", refuse)

    res = TestClient(api.app).get("/projects")

    assert res.status_code == 503
    assert "setup_db.py" in res.json()["detail"]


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
