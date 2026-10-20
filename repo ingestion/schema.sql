-- =====================================================================
-- Intialize with:
-- psql -h localhost -U postgres
-- CREATE DATABASE rag_db;
-- \q
-- psql -U postgres -d rag_db -f schema.sql
-- Run with
-- psql -h localhost -U postgres -d rag_db
--
-- GRAPH MODEL
--   Nodes
--     users -> (:User)   repositories -> (:Repository)
--     commits -> (:Commit)   files -> (:File)
--   Relationships:
--     (:User)-[:OWNS]->(:Repository)                 repositories.owner_id
--     (:User)-[:CONTRIBUTES_TO {contributions}]->(:Repository)
--                                                    repository_contributors
--     (:User)-[:AUTHORED]->(:Commit)                 commits.author_id
--     (:Commit)-[:IN]->(:Repository)                 commits.repository_id
--     (:Commit)-[:PARENT]->(:Commit)                 commit_parents
--     (:Commit)-[:MODIFIES {status, additions, deletions}]->(:File)
--                                                    commit_files
--     (:File)-[:IN]->(:Repository)                   files.repository_id
-- =====================================================================

BEGIN;

-- Will need to be modified to not drop tables after testing is complete

DROP TABLE IF EXISTS commit_files;
DROP TABLE IF EXISTS commit_parents;
DROP TABLE IF EXISTS files;
DROP TABLE IF EXISTS commits;
DROP TABLE IF EXISTS repository_contributors;
DROP TABLE IF EXISTS repositories;
DROP TABLE IF EXISTS users;

CREATE TABLE users (
    id            BIGINT PRIMARY KEY,
    login         VARCHAR(100) NOT NULL,                 -- username
    name          TEXT,
    type          VARCHAR(20) NOT NULL DEFAULT 'User'
                  CHECK (type IN ('User', 'Organization', 'Bot', 'Mannequin')),
    company       TEXT,
    location      TEXT,
    bio           TEXT,
    public_repos  INTEGER,
    followers     INTEGER,
    avatar_url    TEXT,
    html_url      TEXT,
    created_at    TIMESTAMPTZ
);

CREATE UNIQUE INDEX uq_users_login ON users (lower(login));   -- usernames are case-insensitive

CREATE TABLE repositories (
    id                BIGINT PRIMARY KEY,
    owner_id          BIGINT NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    name              VARCHAR(100) NOT NULL,             -- repo name
    full_name         VARCHAR(201) NOT NULL,             -- "user/repo"
    description       TEXT,
    language          TEXT,
    topics            TEXT[],
    fork              BOOLEAN NOT NULL DEFAULT FALSE,
    archived          BOOLEAN NOT NULL DEFAULT FALSE,
    stargazers_count  INTEGER,
    forks_count       INTEGER,
    html_url          TEXT,
    created_at        TIMESTAMPTZ,
    pushed_at         TIMESTAMPTZ
);

CREATE UNIQUE INDEX uq_repositories_full_name ON repositories (lower(full_name));
CREATE INDEX idx_repositories_owner ON repositories (owner_id);

CREATE TABLE repository_contributors (
    repository_id  BIGINT NOT NULL REFERENCES repositories (id) ON DELETE CASCADE,
    user_id        BIGINT NOT NULL REFERENCES users (id)        ON DELETE CASCADE,
    contributions  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repository_id, user_id)
);

CREATE INDEX idx_repo_contributors_user ON repository_contributors (user_id);

-- ---------------------------------------------------------------------
--
-- A SHA is only unique within a repository (forks share SHAs), so the
-- graph key is a surrogate id with UNIQUE (repository_id, sha).
--
-- author_id is the linked GitHub account; the API returns null for it
-- when the commit email isn't tied to an account, so the raw git name
-- and email are kept to allow matching identities later.
--
-- llm_data is filled in later by an LLM job. Suggested shape:
--   {
--     "summary":  "Adds retry logic to the payment webhook",
--     "task":     "payment-reliability",
--     "category": "feature | bugfix | refactor | docs | test | chore",
--     "priority": "critical | high | normal | low",
--     "skills":   ["postgres", "stripe-api"]
--   }
-- Rows where llm_data IS NULL are the ones still waiting for analysis.
--
-- embedding is filled in later by the embedding job, for semantic search:
-- a vector (list of numbers, length set by the model) made from the LLM
-- summary, or from the message until a summary exists (embedding_source).
-- embedding_model records which model made it, so a model change can be
-- re-embedded. Rows where embedding IS NULL are still waiting.
-- Existing databases: run migrations/001_add_commit_embeddings.sql instead
-- of this file, so no data is dropped.
-- ---------------------------------------------------------------------
CREATE TABLE commits (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repository_id     BIGINT NOT NULL REFERENCES repositories (id) ON DELETE CASCADE,
    sha               VARCHAR(64) NOT NULL
                      CHECK (sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    message           TEXT NOT NULL,
    author_id         BIGINT REFERENCES users (id) ON DELETE SET NULL,
    author_name       TEXT,
    author_email      TEXT,
    committed_at      TIMESTAMPTZ,
    additions         INTEGER,
    deletions         INTEGER,
    html_url          TEXT,
    llm_data          TEXT,                              -- could be JSONB to store multiple fields
    embedding         DOUBLE PRECISION[],                -- vector for semantic search
    embedding_model   TEXT,                              -- e.g. openai/text-embedding-3-small
    embedding_source  TEXT CHECK (embedding_source IN ('summary', 'message')),
    UNIQUE (repository_id, sha)
);

CREATE INDEX idx_commits_author     ON commits (author_id);
CREATE INDEX idx_commits_repo_date  ON commits (repository_id, committed_at DESC);
CREATE INDEX idx_commits_llm_todo   ON commits (id) WHERE llm_data IS NULL;
CREATE INDEX idx_commits_embed_todo ON commits (id) WHERE embedding IS NULL;

CREATE TABLE commit_parents (
    commit_id   BIGINT NOT NULL REFERENCES commits (id) ON DELETE CASCADE,
    parent_sha  VARCHAR(64) NOT NULL,
    position    SMALLINT NOT NULL DEFAULT 0,
    PRIMARY KEY (commit_id, parent_sha)
);

CREATE TABLE files (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repository_id  BIGINT NOT NULL REFERENCES repositories (id) ON DELETE CASCADE,
    path           TEXT NOT NULL,
    UNIQUE (repository_id, path)
);

CREATE TABLE commit_files (
    commit_id          BIGINT NOT NULL REFERENCES commits (id) ON DELETE CASCADE,
    file_id            BIGINT NOT NULL REFERENCES files (id)   ON DELETE CASCADE,
    status             VARCHAR(20) NOT NULL
                       CHECK (status IN ('added', 'removed', 'modified', 'renamed',
                                         'copied', 'changed', 'unchanged')),
    additions          INTEGER NOT NULL DEFAULT 0,
    deletions          INTEGER NOT NULL DEFAULT 0,
    previous_filename  TEXT,
    patch              TEXT,                             -- needed by LLM, not Neo4j
    PRIMARY KEY (commit_id, file_id)
);

CREATE INDEX idx_commit_files_file ON commit_files (file_id);

COMMIT;