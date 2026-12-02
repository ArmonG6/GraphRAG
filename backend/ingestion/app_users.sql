-- =====================================================================
-- Local app accounts: username and password, in the 'public' schema of rag_db.
-- Used by app/auth.py.
--
-- Named app_* because public.users already holds GitHub accounts (schema.sql).
--
-- Applied by setup_db.py for every source, and created on first use by the API.
-- Like sources.sql, this file never drops anything: re-running it only adds what is missing.
-- =====================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS app_users (
    id              BIGSERIAL PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE,                  -- lower-case, see app/auth.py
    display_name    TEXT NOT NULL,
    password_hash   TEXT NOT NULL,                         -- "scrypt$<salt>$<hash>", never the password
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A signed-in browser holds a random token. Only its SHA-256 hash is stored.
CREATE TABLE IF NOT EXISTS app_user_sessions (
    token_hash      TEXT PRIMARY KEY,
    user_id         BIGINT NOT NULL REFERENCES app_users (id) ON DELETE CASCADE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_app_user_sessions_user ON app_user_sessions (user_id);

COMMIT;
