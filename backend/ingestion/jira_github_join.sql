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

COMMIT;
