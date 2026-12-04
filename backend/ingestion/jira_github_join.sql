-- =====================================================================
-- Join between the Jira schema (jira, jira_schema.sql) and the GitHub schema
-- (public, schema.sql) in rag_db. Creates views only, no tables.
--
-- Apply after both schemas exist:
--   python setup_db.py --source both
--
-- Join key: jira.users.email_address = public.commits.author_email (case-insensitive).
-- A Jira user with a matching commit email gets that person's commits. Commits with
-- no linked GitHub account still match on email; github_login is then NULL.
-- =====================================================================

BEGIN;

CREATE OR REPLACE VIEW jira.user_github_commits AS
SELECT
    j.account_id    AS jira_account_id,
    j.display_name  AS jira_display_name,
    j.email_address AS email,
    c.id            AS commit_id,
    c.repository_id,
    c.sha,
    c.message,
    c.committed_at,
    c.additions,
    c.deletions,
    c.author_id     AS github_user_id,
    gu.login        AS github_login
FROM jira.users j
JOIN public.commits c
  ON lower(c.author_email) = lower(j.email_address)
LEFT JOIN public.users gu
  ON gu.id = c.author_id
WHERE j.email_address IS NOT NULL;

-- Which Jira boards belong to each project (projects.sql). The board is a loose
-- reference, so LEFT JOIN: a board that was removed from Jira, or not ingested yet,
-- keeps its row here and simply has no name.
CREATE OR REPLACE VIEW public.project_jira_boards_resolved AS
SELECT
    p.id            AS project_id,
    p.slug          AS project_slug,
    p.name          AS project_name,
    p.owner_email,
    pb.site,
    pb.board_jira_id,
    b.uid           AS board_uid,          -- NULL until that board is ingested
    b.name          AS board_name,
    b.type          AS board_type,
    jp.uid          AS jira_project_uid,
    jp.key          AS jira_project_key,
    jp.name         AS jira_project_name
FROM public.projects p
JOIN public.project_jira_boards pb ON pb.project_id = p.id
LEFT JOIN jira.boards b
       ON b.site = pb.site AND b.jira_id = pb.board_jira_id
LEFT JOIN jira.projects jp ON jp.uid = b.project_uid;

COMMIT;
