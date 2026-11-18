-- =====================================================================
-- Migration 002: embedding columns on pull requests (semantic topic search)
--
-- For a database that already has data. Safe to run more than once and
-- never drops anything. Fresh setups get the same columns from schema.sql.
--
-- Run with:
--   psql -h localhost -U postgres -d rag_db -f backend/ingestion/migrations/002_add_pull_request_embeddings.sql
-- or paste it into pgAdmin's Query Tool on rag_db and press F5.
--
--   embedding        vector made from the pull request's LLM summary (list of numbers; length set by the model)
--   embedding_model  model that made it, e.g. 'openai/text-embedding-3-small'
--
-- The same columns as commits have (migration 001). Rows with a summary and
-- embedding IS NULL are the ones still waiting to be embedded.
-- =====================================================================

BEGIN;

ALTER TABLE pull_requests ADD COLUMN IF NOT EXISTS embedding       DOUBLE PRECISION[];
ALTER TABLE pull_requests ADD COLUMN IF NOT EXISTS embedding_model TEXT;

COMMIT;
