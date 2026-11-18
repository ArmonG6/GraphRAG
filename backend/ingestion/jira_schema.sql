-- =====================================================================
-- Jira Cloud schema (REST API v3 + Agile API) in the 'jira' schema of rag_db.
--
-- Load with:
--   python setup_db.py --source jira          (or --source both)
-- or:
--   psql -h localhost -p 5432 -U postgres -d rag_db -f jira_schema.sql
--
-- Lives apart from schema.sql (GitHub, in 'public'): reloading one never touches
-- the other. Re-running this file drops the jira tables only.
--
-- Assumes one Jira site per rag_db. Jira ids are the primary keys; the site is
-- recorded on projects.site.
--
-- GRAPH MODEL (not projected to Neo4j yet)
--   (:JiraUser)-[:ASSIGNED_TO]-(:Issue)           issues.assignee_id
--   (:JiraUser)-[:REPORTED]->(:Issue)             issues.reporter_id
--   (:Issue)-[:IN]->(:Project)                    issues.project_id
--   (:Issue)-[:PART_OF]->(:Issue)                 issues.parent_id (epic / parent)
--   (:Issue)-[:IN_SPRINT]->(:Sprint)              issue_sprints
--   (:Sprint)-[:ON]->(:Board)                     sprints.board_id
--   (:Board)-[:FOR]->(:Project)                   boards.project_id
--   (:JiraUser)-[:CHANGED {field, from, to}]->(:Issue)   issue_changelog
--   (:JiraUser)-[:COMMENTED_ON]->(:Issue)         issue_comments
--   (:JiraUser)-[:LOGGED {seconds}]->(:Issue)     worklogs
--
-- JOIN TO GITHUB (jira_github_join.sql, applied only when the GitHub tables exist):
--   jira.users.email_address = public.commits.author_email   (case-insensitive)
--   public.commits.author_id  -> public.users.id              (GitHub account)
--   View: jira.user_github_commits. Email is the join field: Jira only returns
--   emails for users whose privacy settings allow it, so the link can be missing.
--
-- Sprint and story-point fields are custom fields in Jira. Their ids differ per
-- site, so ingestion maps them to issues.story_points and issue_sprints.
-- =====================================================================

BEGIN;

CREATE SCHEMA IF NOT EXISTS jira;
SET LOCAL search_path TO jira;

-- The join view depends on the GitHub tables too; setup_db.py --source both recreates it.
DROP VIEW IF EXISTS user_github_commits;
DROP TABLE IF EXISTS sync_state;
DROP TABLE IF EXISTS worklogs;
DROP TABLE IF EXISTS issue_comments;
DROP TABLE IF EXISTS issue_changelog;
DROP TABLE IF EXISTS issue_sprints;
DROP TABLE IF EXISTS issues;
DROP TABLE IF EXISTS sprints;
DROP TABLE IF EXISTS boards;
DROP TABLE IF EXISTS projects;
DROP TABLE IF EXISTS issue_types;
DROP TABLE IF EXISTS statuses;
DROP TABLE IF EXISTS users;

-- ---------------------------------------------------------------------
-- Accounts. account_id is Jira's accountId (an opaque string), not a number.
-- email_address is only returned when the user's privacy settings allow it.
-- It is the join key to GitHub commits (see the header).
-- ---------------------------------------------------------------------
CREATE TABLE users (
    account_id     VARCHAR(128) PRIMARY KEY,
    display_name   TEXT NOT NULL,
    email_address  VARCHAR(320),
    account_type   VARCHAR(20) NOT NULL DEFAULT 'atlassian'
                   CHECK (account_type IN ('atlassian', 'app', 'customer', 'unknown')),
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    time_zone      VARCHAR(64),
    avatar_url     TEXT
);

CREATE UNIQUE INDEX uq_users_email ON users (lower(email_address)) WHERE email_address IS NOT NULL;

-- Workflow statuses and issue types are site-wide in Jira.
CREATE TABLE statuses (
    id           BIGINT PRIMARY KEY,
    name         TEXT NOT NULL,
    category     VARCHAR(20) NOT NULL
                 CHECK (category IN ('new', 'indeterminate', 'done')),
    description  TEXT
);

CREATE TABLE issue_types (
    id              BIGINT PRIMARY KEY,
    name            TEXT NOT NULL,
    subtask         BOOLEAN NOT NULL DEFAULT FALSE,
    hierarchy_level SMALLINT,                             -- -1 subtask, 0 standard, 1 epic, ...
    description     TEXT
);

-- ---------------------------------------------------------------------
-- Projects. Several rows are allowed; every issue, board and sprint is
-- tied to one project (or to its board).
-- ---------------------------------------------------------------------
CREATE TABLE projects (
    id               BIGINT PRIMARY KEY,                 -- Jira numeric project id
    key              VARCHAR(255) NOT NULL UNIQUE,       -- "PROJ" (issue key prefix)
    name             TEXT NOT NULL,
    description      TEXT,
    project_type     VARCHAR(50),                        -- software | service_desk | business
    site             TEXT NOT NULL,                      -- "acme.atlassian.net"
    lead_account_id  VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    archived         BOOLEAN NOT NULL DEFAULT FALSE,
    url              TEXT
);

CREATE INDEX idx_projects_lead ON projects (lead_account_id);

-- ---------------------------------------------------------------------
-- Agile boards (Scrum, Kanban, or simple) and their sprints.
-- A board can span several projects. project_id is the primary project.
-- ---------------------------------------------------------------------
CREATE TABLE boards (
    id          BIGINT PRIMARY KEY,
    project_id  BIGINT REFERENCES projects (id) ON DELETE SET NULL,
    name        TEXT NOT NULL,
    type        VARCHAR(20) NOT NULL CHECK (type IN ('scrum', 'kanban', 'simple'))
);

CREATE INDEX idx_boards_project ON boards (project_id);

CREATE TABLE sprints (
    id             BIGINT PRIMARY KEY,
    board_id       BIGINT NOT NULL REFERENCES boards (id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    state          VARCHAR(10) NOT NULL CHECK (state IN ('future', 'active', 'closed')),
    goal           TEXT,
    start_date     TIMESTAMPTZ,
    end_date       TIMESTAMPTZ,
    complete_date  TIMESTAMPTZ
);

CREATE INDEX idx_sprints_board ON sprints (board_id);

-- ---------------------------------------------------------------------
-- Issues: stories, tasks, bugs, epics, subtasks. id is Jira's numeric id,
-- key is the readable one ("PROJ-123").
--
-- description is Atlassian Document Format (JSON) flattened to plain text.
-- parent_id covers the Epic link and subtask parent.
-- llm_data is reserved for an LLM summary, like commits.llm_data in schema.sql.
-- ---------------------------------------------------------------------
CREATE TABLE issues (
    id              BIGINT PRIMARY KEY,
    project_id      BIGINT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    key             VARCHAR(255) NOT NULL UNIQUE,
    summary         TEXT NOT NULL,
    description     TEXT,
    issue_type_id   BIGINT REFERENCES issue_types (id) ON DELETE SET NULL,
    status_id       BIGINT REFERENCES statuses (id) ON DELETE SET NULL,
    priority        VARCHAR(50),
    resolution      VARCHAR(100),
    reporter_id     VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    assignee_id     VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    creator_id      VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    parent_id       BIGINT REFERENCES issues (id) ON DELETE SET NULL,
    story_points    NUMERIC(10, 2),
    labels          TEXT[],
    components      TEXT[],
    due_date        DATE,
    created_at      TIMESTAMPTZ NOT NULL,
    updated_at      TIMESTAMPTZ,
    resolved_at     TIMESTAMPTZ,
    url             TEXT,
    llm_data        TEXT                                 -- could be JSONB, like commits.llm_data
);

CREATE INDEX idx_issues_project_updated ON issues (project_id, updated_at DESC);
CREATE INDEX idx_issues_assignee        ON issues (assignee_id);
CREATE INDEX idx_issues_reporter        ON issues (reporter_id);
CREATE INDEX idx_issues_status          ON issues (status_id);
CREATE INDEX idx_issues_parent          ON issues (parent_id);
CREATE INDEX idx_issues_llm_todo        ON issues (id) WHERE llm_data IS NULL;

-- An issue can sit in several sprints over its life (carried over), and a
-- sprint holds many issues.
CREATE TABLE issue_sprints (
    issue_id   BIGINT NOT NULL REFERENCES issues (id)  ON DELETE CASCADE,
    sprint_id  BIGINT NOT NULL REFERENCES sprints (id) ON DELETE CASCADE,
    PRIMARY KEY (issue_id, sprint_id)
);

CREATE INDEX idx_issue_sprints_sprint ON issue_sprints (sprint_id);

-- ---------------------------------------------------------------------
-- Change history (Jira changelog). One row per changed field per event.
-- Used to track who moved an issue, when, and from which status.
-- ---------------------------------------------------------------------
CREATE TABLE issue_changelog (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    history_id    BIGINT NOT NULL UNIQUE,                -- Jira changelog history id, for upserts
    issue_id      BIGINT NOT NULL REFERENCES issues (id) ON DELETE CASCADE,
    author_id     VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    field         TEXT NOT NULL,                         -- "status", "assignee", "Sprint", ...
    from_value    TEXT,
    to_value      TEXT,
    changed_at    TIMESTAMPTZ NOT NULL
);

CREATE INDEX idx_changelog_issue  ON issue_changelog (issue_id, changed_at);
CREATE INDEX idx_changelog_author ON issue_changelog (author_id, changed_at);

CREATE TABLE issue_comments (
    id          BIGINT PRIMARY KEY,                      -- Jira comment id
    issue_id    BIGINT NOT NULL REFERENCES issues (id) ON DELETE CASCADE,
    author_id   VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    body        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    updated_at  TIMESTAMPTZ
);

CREATE INDEX idx_issue_comments_issue  ON issue_comments (issue_id);
CREATE INDEX idx_issue_comments_author ON issue_comments (author_id);

CREATE TABLE worklogs (
    id                 BIGINT PRIMARY KEY,               -- Jira worklog id
    issue_id           BIGINT NOT NULL REFERENCES issues (id) ON DELETE CASCADE,
    author_id          VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    time_spent_seconds INTEGER NOT NULL CHECK (time_spent_seconds >= 0),
    started_at         TIMESTAMPTZ NOT NULL,
    comment            TEXT
);

CREATE INDEX idx_worklogs_issue  ON worklogs (issue_id);
CREATE INDEX idx_worklogs_author ON worklogs (author_id, started_at);

-- Watermark per project and resource, so incremental ingestion can resume.
CREATE TABLE sync_state (
    project_id      BIGINT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    resource        VARCHAR(50) NOT NULL,                 -- "issues", "boards", "sprints", ...
    last_synced_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (project_id, resource)
);

COMMIT;
