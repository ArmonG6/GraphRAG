-- =====================================================================
-- Intialize with:
-- psql -h localhost -U postgres
-- CREATE DATABASE rag_db;
-- \q
-- psql -U postgres -d rag_db -f schema.sql
-- Run with
-- psql -h localhost -U postgres -d rag_db
--
-- GitHub tables live in 'public'. The Jira tables live in the 'jira' schema
-- (jira_schema.sql). Loading one does not touch the other; see setup_db.py.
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
--
--   Pull requests (not loaded into Neo4j yet; suggested mapping):
--     pull_requests -> (:PullRequest)
--     (:User)-[:OPENED]->(:PullRequest)              pull_requests.author_id
--     (:PullRequest)-[:IN]->(:Repository)            pull_requests.repository_id
--     (:PullRequest)-[:INCLUDES]->(:Commit)          pull_request_commits (matched on sha)
--     (:PullRequest)-[:MERGED_AS]->(:Commit)         pull_requests.merge_commit_sha (matched on sha)
--     (:User)-[:REVIEWED {state, submitted_at}]->(:PullRequest)
--                                                    pull_request_reviews
--     (:User)-[:COMMENTED_ON {kind, path}]->(:PullRequest)
--                                                    pull_request_comments
-- =====================================================================

BEGIN;

-- Pin to public so these tables never land in the jira schema.
SET LOCAL search_path TO public;

-- Will need to be modified to not drop tables after testing is complete

-- The Jira-GitHub join view depends on these tables; setup_db.py --source both recreates it.
DROP VIEW IF EXISTS jira.user_github_commits;
DROP TABLE IF EXISTS pull_request_comments;
DROP TABLE IF EXISTS pull_request_reviews;
DROP TABLE IF EXISTS pull_request_commits;
DROP TABLE IF EXISTS pull_requests;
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
-- summary in llm_data, so a commit is embedded only once it has a summary.
-- embedding_model records which model made it, so a model change can be
-- re-embedded. Rows with a summary and embedding IS NULL are still waiting.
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
    UNIQUE (repository_id, sha)
);

CREATE INDEX idx_commits_author     ON commits (author_id);
CREATE INDEX idx_commits_repo_date  ON commits (repository_id, committed_at DESC);
CREATE INDEX idx_commits_llm_todo   ON commits (id) WHERE llm_data IS NULL;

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

-- ---------------------------------------------------------------------
-- Pull requests, their reviews and comments (GitHub API).
--
-- id is GitHub's id. author_id / reviewer_id are NULL when the account was
-- deleted (GitHub shows it as "ghost").
--
-- pull_request_commits.sha is not a foreign key: a PR can list commits that
-- were never ingested (force-pushed away, or outside the SINCE range).
-- Join on (repository_id, sha) to commits, like commit_parents.
--
-- Squash- and rebase-merged PRs: the branch commits never reach the default
-- branch, so pull_request_commits matches nothing in commits. The commit that
-- did land is merge_commit_sha. To find the commits a merged PR produced,
-- use both: pull_request_commits for merge commits, merge_commit_sha for squashes.
--
-- Reviews keep only submitted states. PENDING (an unsubmitted draft review)
-- is skipped.
--
-- Comments come in two kinds:
--   conversation  general comments on the PR page (GitHub's "issue comments")
--   review        comments on a line of the diff; path is the file, and
--                 review_id the review they were part of
-- The two kinds have separate GitHub id ranges, so the key is (kind, github_id).
--
-- llm_data is reserved for an LLM summary of the PR, like commits.llm_data.
--
-- embedding and embedding_model work as on commits: a vector made from the
-- summary in llm_data for semantic search, and the model that made it.
-- Rows with a summary and embedding IS NULL are still waiting.
-- Existing databases: run migrations/002_add_pull_request_embeddings.sql
-- instead of this file, so no data is dropped.
-- ---------------------------------------------------------------------
CREATE TABLE pull_requests (
    id                BIGINT PRIMARY KEY,
    repository_id     BIGINT NOT NULL REFERENCES repositories (id) ON DELETE CASCADE,
    number            INTEGER NOT NULL,
    title             TEXT NOT NULL,
    body              TEXT,
    state             VARCHAR(10) NOT NULL CHECK (state IN ('open', 'closed')),
    draft             BOOLEAN NOT NULL DEFAULT FALSE,
    author_id         BIGINT REFERENCES users (id) ON DELETE SET NULL,
    created_at        TIMESTAMPTZ NOT NULL,
    closed_at         TIMESTAMPTZ,
    merged_at         TIMESTAMPTZ,                       -- NULL if closed without merging, or still open
    merge_commit_sha  VARCHAR(64),
    html_url          TEXT,
    llm_data          TEXT,
    embedding         DOUBLE PRECISION[],                -- vector for semantic search
    embedding_model   TEXT,                              -- e.g. openai/text-embedding-3-small
    UNIQUE (repository_id, number)
);

CREATE INDEX idx_pull_requests_author ON pull_requests (author_id);

CREATE TABLE pull_request_commits (
    pull_request_id  BIGINT NOT NULL REFERENCES pull_requests (id) ON DELETE CASCADE,
    sha              VARCHAR(64) NOT NULL,
    PRIMARY KEY (pull_request_id, sha)
);

CREATE INDEX idx_pr_commits_sha ON pull_request_commits (sha);

CREATE TABLE pull_request_reviews (
    id               BIGINT PRIMARY KEY,
    pull_request_id  BIGINT NOT NULL REFERENCES pull_requests (id) ON DELETE CASCADE,
    reviewer_id      BIGINT REFERENCES users (id) ON DELETE SET NULL,
    state            VARCHAR(20) NOT NULL
                     CHECK (state IN ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED')),
    body             TEXT,
    commit_sha       VARCHAR(64),                        -- the PR head when the review was submitted
    submitted_at     TIMESTAMPTZ,
    html_url         TEXT
);

CREATE INDEX idx_pr_reviews_pr       ON pull_request_reviews (pull_request_id);
CREATE INDEX idx_pr_reviews_reviewer ON pull_request_reviews (reviewer_id);

CREATE TABLE pull_request_comments (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    github_id        BIGINT NOT NULL,
    kind             VARCHAR(15) NOT NULL CHECK (kind IN ('conversation', 'review')),
    pull_request_id  BIGINT NOT NULL REFERENCES pull_requests (id) ON DELETE CASCADE,
    author_id        BIGINT REFERENCES users (id) ON DELETE SET NULL,
    review_id        BIGINT,                             -- review comments only; not a FK (PENDING reviews are skipped)
    path             TEXT,                               -- review comments only
    body             TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL,
    html_url         TEXT,
    UNIQUE (kind, github_id)
);

CREATE INDEX idx_pr_comments_pr     ON pull_request_comments (pull_request_id);
CREATE INDEX idx_pr_comments_author ON pull_request_comments (author_id);

COMMIT;