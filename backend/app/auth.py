"""Local username and password accounts, kept in rag_db (ingestion/app_users.sql).

Passwords are hashed with scrypt from the standard library. Signing in returns a random
token; only its SHA-256 hash is stored, so a copy of the table cannot be replayed as a session.

The functions take a database cursor, like ingestion/sources.py, so the API decides when
to commit and the tests need no database.
"""

import base64
import hashlib
import hmac
import re
import secrets
from pathlib import Path

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "ingestion" / "app_users.sql"

USERNAME_PATTERN = re.compile(r"^[a-z0-9_.-]{3,32}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256
SESSION_DAYS = 14

_SCRYPT = dict(n=2**14, r=8, p=1, dklen=32)


class AuthError(ValueError):
    """The username or password does not meet the rules; the message is shown to the user."""


class UsernameTaken(Exception):
    pass


def normalize_username(raw):
    """The username as stored: trimmed, lower-case. Raises AuthError when it breaks the rules."""
    username = (raw or "").strip().lower()
    if not USERNAME_PATTERN.match(username):
        raise AuthError("Username must be 3-32 characters: letters, digits, '.', '_' or '-'.")
    return username


def check_password(password):
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters.")


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password, stored):
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest_b64)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt_b64), **_SCRYPT)
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(digest, expected)


# Checked when the username is unknown, so a failed sign-in takes as long either way.
_UNKNOWN_USER_HASH = hash_password(secrets.token_urlsafe(16))


def ensure_schema(conn):
    """Create the users tables from app_users.sql if they are missing. Returns True when it ran."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.app_users')")
        if cur.fetchone()[0] is not None:
            return False
        cur.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
    return True


def create_user(cur, username, password, display_name):
    """Add an account. Raises UsernameTaken when the name exists. Returns the new user."""
    cur.execute(
        "INSERT INTO app_users (username, display_name, password_hash) VALUES (%s, %s, %s) "
        "ON CONFLICT (username) DO NOTHING RETURNING id",
        (username, display_name, hash_password(password)),
    )
    row = cur.fetchone()
    if row is None:
        raise UsernameTaken(username)
    return {"id": row[0], "username": username, "display_name": display_name}


def authenticate(cur, raw_username, password):
    """The user when the username and password match, else None."""
    username = (raw_username or "").strip().lower()
    cur.execute("SELECT id, display_name, password_hash FROM app_users WHERE username = %s", (username,))
    row = cur.fetchone()
    stored = row[2] if row else _UNKNOWN_USER_HASH
    if not verify_password(password or "", stored) or row is None:
        return None
    return {"id": row[0], "username": username, "display_name": row[1]}


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def open_session(cur, user_id):
    """Start a session for the user and return its token. The browser keeps the token; the table keeps its hash."""
    token = secrets.token_urlsafe(32)
    cur.execute(
        "INSERT INTO app_user_sessions (token_hash, user_id, expires_at) "
        "VALUES (%s, %s, now() + make_interval(days => %s))",
        (_token_hash(token), user_id, SESSION_DAYS),
    )
    return token


def close_session(cur, token):
    cur.execute("DELETE FROM app_user_sessions WHERE token_hash = %s", (_token_hash(token),))


def token_from_header(authorization):
    """The token in an 'Authorization: Bearer <token>' header, or None."""
    scheme, _, token = (authorization or "").strip().partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None
