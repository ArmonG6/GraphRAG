-- =====================================================================
-- Projects: a workspace one user owns, holding any number of repositories
-- and any number of Jira boards.
--
--   projects                 the workspace: owner, slug, name
--     ├─ project_repositories  which repositories are in it (many-to-many)
--     └─ project_jira_boards   which Jira boards are in it (many-to-many)
--
-- Applied by setup_db.py after schema.sql, because it refers to that schema's
-- users and repositories. Re-running it only adds what is missing: projects and
-- their memberships are app data, not ingested data, so nothing here is dropped.
--
-- OWNER. Sign-in is a simulated email sign-in today (SCRUM-49 will store real
-- users), so a project belongs to an email address. owner_id records the same
-- person's GitHub account when they have one in public.users, and is NULL for
-- somebody whose commits were never ingested.
--
-- NO FOREIGN KEY to users or jira.boards. Both are rebuilt from scratch by
-- schema.sql and jira_schema.sql (`DROP TABLE users` / `DROP TABLE boards`), and a
-- foreign key from app data would make those reloads fail. A dangling reference
-- is harmless: a join simply finds nothing, and jira_github_join.sql resolves the
-- boards into project_jira_boards_resolved.
--
-- The same goes for repositories: repository_id is repositories.id as GitHub reports
-- it, which does not change when a repository is re-ingested, so a project keeps its
-- repositories across a schema reload even though the table was dropped and rebuilt.
-- =====================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS projects (
    id          BIGSERIAL PRIMARY KEY,
    owner_email TEXT NOT NULL,                                   -- the signed-in user
    owner_id    BIGINT,                                          -- their GitHub account (users.id), if known
    slug        TEXT NOT NULL UNIQUE,                            -- short handle: URLs, CLI, the picker
    name        TEXT NOT NULL,
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- "the projects this person owns", case-insensitively (mail domains vary in case).
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects (lower(owner_email));
CREATE INDEX IF NOT EXISTS idx_projects_owner_id ON projects (owner_id) WHERE owner_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS project_repositories (
    project_id    BIGINT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    repository_id BIGINT NOT NULL,                                 -- repositories.id (GitHub's id)
    added_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, repository_id)
);

-- "which projects is this repository in", for the picker and for scoping.
CREATE INDEX IF NOT EXISTS idx_project_repositories_repo
    ON project_repositories (repository_id);

CREATE TABLE IF NOT EXISTS project_jira_boards (
    project_id    BIGINT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    site          TEXT NOT NULL,                                  -- "acme.atlassian.net"
    board_jira_id BIGINT NOT NULL,                                -- jira.boards.jira_id on that site
    added_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, site, board_jira_id)
);

CREATE INDEX IF NOT EXISTS idx_project_jira_boards_site
    ON project_jira_boards (site, board_jira_id);

COMMIT;
