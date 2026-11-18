-- =====================================================================
-- The sources registry: every GitHub repository and Jira project the app
-- knows about, in the 'public' schema of rag_db.
--
-- Applied by setup_db.py for every source (it is small, and it has to survive a
-- reload of schema.sql or jira_schema.sql), or by hand:
--   psql -h localhost -p 5432 -U postgres -d rag_db -f sources.sql
--
-- This file never drops anything: re-running it only adds what is missing.
-- The ingested data itself lives in public.* (GitHub) and jira.* (Jira); this
-- table records which of those were asked for, whether they are answered from,
-- and when they were last ingested.
-- =====================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS sources (
    id              BIGSERIAL PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('github', 'jira')),
    -- github: "owner/name". jira: "<site>/<PROJECTKEY>", e.g. "acme.atlassian.net/SCRUM".
    external_id     TEXT NOT NULL,
    label           TEXT,                                  -- what the picker shows
    site            TEXT,                                  -- jira only: host, e.g. acme.atlassian.net
    project_key     TEXT,                                  -- jira only: "SCRUM"
    -- selected sources are the ones questions are answered from, and what a plain
    -- `run.py --all` ingests. Unselected sources stay in the database, ignored.
    selected        BOOLEAN NOT NULL DEFAULT TRUE,
    last_synced_at  TIMESTAMPTZ,
    last_error      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, external_id),
    -- A Jira source is always one project on one site.
    CHECK (kind <> 'jira' OR (site IS NOT NULL AND project_key IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_sources_selected ON sources (kind) WHERE selected;

COMMIT;
