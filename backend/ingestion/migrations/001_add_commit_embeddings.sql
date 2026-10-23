-- =====================================================================
-- Migration 001: embedding columns on commits (semantic topic search)
--
-- For a database that already has data. Safe to run more than once and
-- never drops anything. Fresh setups get the same columns from schema.sql.
--
-- Run with:
--   psql -h localhost -U postgres -d rag_db -f backend/ingestion/migrations/001_add_commit_embeddings.sql
-- or paste it into pgAdmin's Query Tool on rag_db and press F5.
--
--   embedding         vector made from the commit (list of numbers; length set by the model)
--   embedding_model   model that made it, e.g. 'openai/text-embedding-3-small'
--   embedding_source  text that was embedded: 'summary' (from llm_data) or 'message'
--
-- Rows where embedding IS NULL are the ones still waiting to be embedded.
-- =====================================================================

BEGIN;

ALTER TABLE commits ADD COLUMN IF NOT EXISTS embedding        DOUBLE PRECISION[];
ALTER TABLE commits ADD COLUMN IF NOT EXISTS embedding_model  TEXT;
ALTER TABLE commits ADD COLUMN IF NOT EXISTS embedding_source TEXT
    CHECK (embedding_source IN ('summary', 'message'));

CREATE INDEX IF NOT EXISTS idx_commits_embed_todo ON commits (id) WHERE embedding IS NULL;

COMMIT;
