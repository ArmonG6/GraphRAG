import pytest
from fastapi.testclient import TestClient

from app import api, auth


class FakeCursor:
    """Returns the queued rows from fetchone(), in order; records every statement."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def close(self):
        pass


def test_password_hash_round_trip_and_rejects_wrong_password():
    stored = auth.hash_password("correct horse")
    assert stored.startswith("scrypt$")
    assert "correct horse" not in stored
    assert auth.verify_password("correct horse", stored)
    assert not auth.verify_password("correct horses", stored)
    assert not auth.verify_password("correct horse", "not-a-hash")


def test_username_is_trimmed_lower_cased_and_checked():
    assert auth.normalize_username("  Ada.Park_1 ") == "ada.park_1"
    for bad in ("ab", "has space", "x" * 33, ""):
        with pytest.raises(auth.AuthError):
            auth.normalize_username(bad)


def test_password_length_is_checked():
    with pytest.raises(auth.AuthError):
        auth.check_password("short")
    auth.check_password("long enough")


def test_token_comes_from_bearer_header_only():
    assert auth.token_from_header("Bearer abc123") == "abc123"
    assert auth.token_from_header("bearer abc123") == "abc123"
    assert auth.token_from_header("Basic abc123") is None
    assert auth.token_from_header(None) is None


def test_authenticate_matches_only_the_right_password():
    row = (7, "Ada Park", auth.hash_password("correct horse"))

    assert auth.authenticate(FakeCursor([row]), " ADA ", "correct horse") == {
        "id": 7, "username": "ada", "display_name": "Ada Park",
    }
    assert auth.authenticate(FakeCursor([row]), "ada", "wrong password") is None
    assert auth.authenticate(FakeCursor([None]), "nobody", "correct horse") is None


def test_session_stores_only_the_token_hash():
    cur = FakeCursor()
    token = auth.open_session(cur, 7)
    _sql, params = cur.executed[0]
    assert token not in params
    assert params[0] == auth._token_hash(token)


@pytest.fixture
def client(monkeypatch):
    cursor = FakeCursor()
    monkeypatch.setattr(api, "_accounts", lambda: FakeConn(cursor))
    return TestClient(api.app), cursor


def test_register_rejects_a_short_password_before_touching_the_database(monkeypatch):
    def no_database():
        raise AssertionError("validation should come first")

    monkeypatch.setattr(api, "_accounts", no_database)
    response = TestClient(api.app).post("/auth/register", json={"username": "ada", "password": "short"})
    assert response.status_code == 422
    assert "at least 8" in response.json()["detail"]


def test_register_reports_a_taken_username(client):
    test_client, cursor = client
    cursor.rows = [None]  # INSERT ... ON CONFLICT DO NOTHING returned no row
    response = test_client.post("/auth/register", json={"username": "ada", "password": "correct horse"})
    assert response.status_code == 409


def test_login_with_wrong_password_is_unauthorized(client):
    test_client, cursor = client
    cursor.rows = [(7, "Ada", auth.hash_password("correct horse"))]
    response = test_client.post("/auth/login", json={"username": "ada", "password": "nope nope"})
    assert response.status_code == 401
    assert "token" not in response.json()
