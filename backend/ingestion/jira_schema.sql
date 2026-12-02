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
-- SEVERAL JIRA SITES
--   A database can hold issues from more than one Jira Cloud site. Jira numbers
--   projects, issues, comments and sprints per site, so "PROJ-1" or issue id 10001
--   can exist on two sites and mean different things. Every row therefore carries
--   its site (the host, e.g. acme.atlassian.net), and the natural keys are
--   (site, jira_id) and (site, key), not the bare Jira id. Each table has its own
--   surrogate uid, which is what foreign keys and Neo4j pg_id point at.
--   Atlassian account ids are site-independent, so users are keyed on account_id
--   alone and one person is one row across sites.
--
-- GRAPH MODEL (see sync_jira_graph.py)
--   (:JiraUser)-[:ASSIGNED_TO]-(:Issue)           issues.assignee_id
--   (:JiraUser)-[:REPORTED]->(:Issue)             issues.reporter_id
--   (:JiraUser)-[:CREATED]->(:Issue)              issues.creator_id
--   (:Issue)-[:IN]->(:JiraProject)                issues.project_uid
--   (:Issue)-[:PART_OF]->(:Issue)                 issues.parent_uid (epic / parent)
--   (:Issue)-[:IN_SPRINT]->(:JiraSprint)          issue_sprints
--   (:JiraSprint)-[:ON]->(:JiraBoard)             sprints.board_uid
--   (:JiraBoard)-[:FOR]->(:JiraProject)           boards.project_uid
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

-- The join views depend on these tables too; setup_db.py --source both recreates them.
-- user_github_commits is in this schema; the project boards view is in public (projects.sql).
DROP VIEW IF EXISTS user_github_commits;
DROP VIEW IF EXISTS public.project_jira_boards_resolved;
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

-- Workflow statuses and issue types are configured per site.
CREATE TABLE statuses (
    uid          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site         TEXT NOT NULL,
    jira_id      BIGINT NOT NULL,
    name         TEXT NOT NULL,
    category     VARCHAR(20) NOT NULL
                 CHECK (category IN ('new', 'indeterminate', 'done')),
    description  TEXT,
    UNIQUE (site, jira_id)
);

CREATE TABLE issue_types (
    uid              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site             TEXT NOT NULL,
    jira_id          BIGINT NOT NULL,
    name             TEXT NOT NULL,
    subtask          BOOLEAN NOT NULL DEFAULT FALSE,
    hierarchy_level  SMALLINT,                             -- -1 subtask, 0 standard, 1 epic, ...
    description      TEXT,
    UNIQUE (site, jira_id)
);

-- ---------------------------------------------------------------------
-- Projects. Several rows are allowed, and the same key can exist on two
-- sites; the site is part of the key. Every issue, board and sprint is
-- tied to one project (or to its board).
-- ---------------------------------------------------------------------
CREATE TABLE projects (
    uid              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site             TEXT NOT NULL,                      -- "acme.atlassian.net"
    jira_id          BIGINT NOT NULL,                    -- Jira numeric project id
    key              VARCHAR(255) NOT NULL,              -- "PROJ" (issue key prefix)
    name             TEXT NOT NULL,
    description      TEXT,
    project_type     VARCHAR(50),                        -- software | service_desk | business
    lead_account_id  VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    archived         BOOLEAN NOT NULL DEFAULT FALSE,
    url              TEXT,
    UNIQUE (site, jira_id),
    UNIQUE (site, key)
);

CREATE INDEX idx_projects_lead ON projects (lead_account_id);

-- ---------------------------------------------------------------------
-- Agile boards (Scrum, Kanban, or simple) and their sprints.
-- A board can span several projects. project_uid is the primary project.
-- ---------------------------------------------------------------------
CREATE TABLE boards (
    uid          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site         TEXT NOT NULL,
    jira_id      BIGINT NOT NULL,
    project_uid  BIGINT REFERENCES projects (uid) ON DELETE SET NULL,
    name         TEXT NOT NULL,
    type         VARCHAR(20) NOT NULL CHECK (type IN ('scrum', 'kanban', 'simple')),
    UNIQUE (site, jira_id)
);

CREATE INDEX idx_boards_project ON boards (project_uid);

CREATE TABLE sprints (
    uid            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site           TEXT NOT NULL,
    jira_id        BIGINT NOT NULL,
    board_uid      BIGINT NOT NULL REFERENCES boards (uid) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    state          VARCHAR(10) NOT NULL CHECK (state IN ('future', 'active', 'closed')),
    goal           TEXT,
    start_date     TIMESTAMPTZ,
    end_date       TIMESTAMPTZ,
    complete_date  TIMESTAMPTZ,
    UNIQUE (site, jira_id)
);

CREATE INDEX idx_sprints_board ON sprints (board_uid);

-- ---------------------------------------------------------------------
-- Issues: stories, tasks, bugs, epics, subtasks. jira_id is Jira's numeric
-- id, key is the readable one ("PROJ-123"); both are only unique per site.
--
-- description is Atlassian Document Format (JSON) flattened to plain text.
-- parent_uid covers the Epic link and subtask parent.
-- llm_data is reserved for an LLM summary, like commits.llm_data in schema.sql.
-- ---------------------------------------------------------------------
CREATE TABLE issues (
    uid             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site            TEXT NOT NULL,
    jira_id         BIGINT NOT NULL,
    project_uid     BIGINT NOT NULL REFERENCES projects (uid) ON DELETE CASCADE,
    key             VARCHAR(255) NOT NULL,
    summary         TEXT NOT NULL,
    description     TEXT,
    issue_type_uid  BIGINT REFERENCES issue_types (uid) ON DELETE SET NULL,
    status_uid      BIGINT REFERENCES statuses (uid) ON DELETE SET NULL,
    priority        VARCHAR(50),
    resolution      VARCHAR(100),
    reporter_id     VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    assignee_id     VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    creator_id      VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    parent_uid      BIGINT REFERENCES issues (uid) ON DELETE SET NULL,
    story_points    NUMERIC(10, 2),
    labels          TEXT[],
    components      TEXT[],
    due_date        DATE,
    created_at      TIMESTAMPTZ NOT NULL,
    updated_at      TIMESTAMPTZ,
    resolved_at     TIMESTAMPTZ,
    url             TEXT,
    llm_data        TEXT,                                -- could be JSONB, like commits.llm_data
    UNIQUE (site, jira_id),
    UNIQUE (site, key)
);

CREATE INDEX idx_issues_project_updated ON issues (project_uid, updated_at DESC);
CREATE INDEX idx_issues_assignee        ON issues (assignee_id);
CREATE INDEX idx_issues_reporter        ON issues (reporter_id);
CREATE INDEX idx_issues_status          ON issues (status_uid);
CREATE INDEX idx_issues_parent          ON issues (parent_uid);
CREATE INDEX idx_issues_llm_todo        ON issues (uid) WHERE llm_data IS NULL;

-- An issue can sit in several sprints over its life (carried over), and a
-- sprint holds many issues.
CREATE TABLE issue_sprints (
    issue_uid   BIGINT NOT NULL REFERENCES issues (uid)  ON DELETE CASCADE,
    sprint_uid  BIGINT NOT NULL REFERENCES sprints (uid) ON DELETE CASCADE,
    PRIMARY KEY (issue_uid, sprint_uid)
);

CREATE INDEX idx_issue_sprints_sprint ON issue_sprints (sprint_uid);

-- ---------------------------------------------------------------------
-- Change history (Jira changelog). One row per changed field per event.
-- Used to track who moved an issue, when, and from which status.
-- history_id is Jira's changelog id, unique per site.
-- ---------------------------------------------------------------------
CREATE TABLE issue_changelog (
    uid           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site          TEXT NOT NULL,
    history_id    BIGINT NOT NULL,                       -- Jira changelog history id, for upserts
    issue_uid     BIGINT NOT NULL REFERENCES issues (uid) ON DELETE CASCADE,
    author_id     VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    field         TEXT NOT NULL,                         -- "status", "assignee", "Sprint", ...
    from_value    TEXT,
    to_value      TEXT,
    changed_at    TIMESTAMPTZ NOT NULL,
    UNIQUE (site, history_id, field)                     -- one history can change several fields
);

CREATE INDEX idx_changelog_issue  ON issue_changelog (issue_uid, changed_at);
CREATE INDEX idx_changelog_author ON issue_changelog (author_id, changed_at);

CREATE TABLE issue_comments (
    uid          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site         TEXT NOT NULL,
    jira_id      BIGINT NOT NULL,                        -- Jira comment id
    issue_uid    BIGINT NOT NULL REFERENCES issues (uid) ON DELETE CASCADE,
    author_id    VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    body         TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    updated_at   TIMESTAMPTZ,
    UNIQUE (site, jira_id)
);

CREATE INDEX idx_issue_comments_issue  ON issue_comments (issue_uid);
CREATE INDEX idx_issue_comments_author ON issue_comments (author_id);

CREATE TABLE worklogs (
    uid                 BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site                TEXT NOT NULL,
    jira_id             BIGINT NOT NULL,                 -- Jira worklog id
    issue_uid           BIGINT NOT NULL REFERENCES issues (uid) ON DELETE CASCADE,
    author_id           VARCHAR(128) REFERENCES users (account_id) ON DELETE SET NULL,
    time_spent_seconds  INTEGER NOT NULL CHECK (time_spent_seconds >= 0),
    started_at          TIMESTAMPTZ NOT NULL,
    comment             TEXT,
    UNIQUE (site, jira_id)
);

CREATE INDEX idx_worklogs_issue  ON worklogs (issue_uid);
CREATE INDEX idx_worklogs_author ON worklogs (author_id, started_at);

-- Watermark per project and resource, so incremental ingestion can resume.
CREATE TABLE sync_state (
    project_uid     BIGINT NOT NULL REFERENCES projects (uid) ON DELETE CASCADE,
    resource        VARCHAR(50) NOT NULL,                 -- "issues", "boards", "sprints", ...
    last_synced_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (project_uid, resource)
);

COMMIT;
