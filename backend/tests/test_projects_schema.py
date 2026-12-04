"""The projects schema: a workspace owned by a user, holding repositories and Jira boards."""

from ingestion import setup_db

PROJECTS = setup_db.HERE / "projects.sql"
JOIN = setup_db.HERE / "jira_github_join.sql"
SCHEMA = setup_db.HERE / "schema.sql"
JIRA_SCHEMA = setup_db.HERE / "jira_schema.sql"


def test_projects_are_created_where_the_repositories_are():
    """projects.sql refers to public.repositories, so a Jira-only database has no projects."""
    assert "projects.sql" in setup_db.FILES["github"]
    assert "projects.sql" in setup_db.FILES["both"]
    assert "projects.sql" not in setup_db.FILES["jira"]


def test_projects_are_applied_after_the_tables_they_point_at():
    for source in ("github", "both"):
        files = setup_db.FILES[source]
        assert files.index("projects.sql") > files.index("schema.sql")
    # the resolved-board view reads the projects tables, so it comes after them
    assert setup_db.FILES["both"].index("jira_github_join.sql") > \
        setup_db.FILES["both"].index("projects.sql")


def test_the_projects_file_never_drops_anything():
    """Projects are app data: a schema reload must not take them with it."""
    text = PROJECTS.read_text(encoding="utf-8").upper()
    # the comment explains the data schemas' drops; this file must not perform any
    statements = [line for line in text.splitlines() if not line.strip().startswith("--")]
    assert not [line for line in statements if "DROP " in line]
    assert "CREATE TABLE IF NOT EXISTS" in text


def test_a_repository_is_linked_by_name_so_it_can_be_added_before_ingestion():
    """repositories.id only exists after an ingest; the link has to work before that."""
    text = PROJECTS.read_text(encoding="utf-8")
    assert "full_name  TEXT NOT NULL" in text
    assert "repository_id" not in text


def test_a_project_belongs_to_one_user():
    text = PROJECTS.read_text(encoding="utf-8")
    assert "owner_email TEXT NOT NULL" in text
    assert "owner_id    BIGINT" in text  # their GitHub account, when there is one


def test_projects_link_any_number_of_repositories_and_boards():
    text = PROJECTS.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS project_repositories" in text
    assert "CREATE TABLE IF NOT EXISTS project_jira_boards" in text
    # many-to-many in both directions: a repository and a board can be in several projects
    assert "PRIMARY KEY (project_id, full_name)" in text
    assert "PRIMARY KEY (project_id, site, board_jira_id)" in text


def test_references_to_ingested_data_are_loose_so_reloads_keep_the_projects():
    """
    users, repositories and boards are all dropped and rebuilt by the data schemas. A foreign
    key from a project would make those drops fail, or cascade the projects away.
    """
    text = PROJECTS.read_text(encoding="utf-8")
    assert "REFERENCES users" not in text
    assert "REFERENCES repositories" not in text
    assert "REFERENCES jira." not in text
    assert "NO FOREIGN KEY" in text


def test_the_reload_does_not_remove_project_tables():
    """schema.sql knows nothing about projects: they survive, and their links reconnect."""
    assert "project_" not in SCHEMA.read_text(encoding="utf-8")


def test_the_jira_reload_drops_the_board_view_first():
    """A view over jira.boards blocks DROP TABLE boards, so it has to go before the drops."""
    text = JIRA_SCHEMA.read_text(encoding="utf-8")
    assert "DROP VIEW IF EXISTS public.project_jira_boards_resolved" in text
    assert text.index("DROP VIEW IF EXISTS public.project_jira_boards_resolved") < \
        text.index("DROP TABLE IF EXISTS boards")


def test_boards_resolve_into_a_view_that_tolerates_a_missing_board():
    text = JOIN.read_text(encoding="utf-8")
    assert "CREATE OR REPLACE VIEW public.project_jira_boards_resolved" in text
    # LEFT JOIN: a board that was never ingested keeps its row in the project
    assert "LEFT JOIN jira.boards" in text
    assert "b.site = pb.site" in text and "b.jira_id = pb.board_jira_id" in text


def test_a_project_reports_ingestion_when_it_has_finished():
    """
    The repository row exists early; the graph projection and expertise follow. A project must
    not call a repository "ingested" while those are still running.
    """
    from app import projects_store

    source = __import__("inspect").getsource(projects_store)
    assert "'ingested', s.last_synced_at IS NOT NULL" in source
    assert "'ingested', r.id IS NOT NULL" not in source
