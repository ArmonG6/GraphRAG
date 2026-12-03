"""The SQL for projects, in one place.

A project is a workspace one person owns, holding any number of repositories and any number
of Jira boards (schema: ingestion/projects.sql). Everything here takes an open cursor, like
ingestion/sources.py, so the API layer stays transport and the SQL can be replaced without
touching the endpoints — or the other way round.

References to ingested data are loose by design: a repository is joined on repositories.id
(GitHub's id, stable across re-ingests) and a board on (site, jira_id). A project keeps its
membership even while that data is being rebuilt; the join simply finds nothing.
"""

from pathlib import Path

SCHEMA_FILE = Path(__file__).resolve().parents[1] / "ingestion" / "projects.sql"
TABLES = ("public.projects", "public.project_repositories", "public.project_jira_boards")

# A project, with what it holds. Boards are LEFT JOINed through the resolving view
# (jira_github_join.sql) when that exists, so a board that is not ingested yet still appears,
# without a name. A database set up without Jira has no view: the same query then reports the
# board reference only, which is why the join and the two board columns are substituted.
PROJECTS = """
SELECT p.id, p.slug, p.name, p.description, p.owner_email, p.owner_id,
       p.created_at, p.updated_at,
       gu.login AS owner_login,
       coalesce(json_agg(DISTINCT jsonb_build_object(
                    'full_name', pr.full_name,
                    -- "ingested" means the ingestion *finished*: the repository row appears
                    -- early, while the graph projection and expertise are still to come.
                    'ingested', s.last_synced_at IS NOT NULL,
                    'linked', r.id IS NOT NULL,
                    'source_id', s.id,
                    'last_synced_at', s.last_synced_at,
                    'last_error', s.last_error,
                    'commits', coalesce(cc.commits, 0),
                    'summarized', coalesce(cc.summarized, 0)))
                FILTER (WHERE pr.full_name IS NOT NULL), '[]') AS repositories,
       coalesce(json_agg(DISTINCT jsonb_build_object(
                    'site', pb.site, 'board_jira_id', pb.board_jira_id,
                    'name', {board_name},
                    'project_key', coalesce({board_key}, pb.jira_project_key),
                    -- "ingested" means its Jira project's ingestion finished, like a repository.
                    'ingested', js.last_synced_at IS NOT NULL,
                    'source_id', js.id,
                    'last_synced_at', js.last_synced_at,
                    'last_error', js.last_error))
                FILTER (WHERE pb.board_jira_id IS NOT NULL), '[]') AS boards
FROM projects p
LEFT JOIN users gu ON gu.id = p.owner_id
LEFT JOIN project_repositories pr ON pr.project_id = p.id
LEFT JOIN repositories r ON r.full_name = pr.full_name
LEFT JOIN (
    SELECT repository_id, count(*) AS commits, count(llm_data) AS summarized
    FROM commits GROUP BY repository_id
) cc ON cc.repository_id = r.id
LEFT JOIN sources s ON s.kind = 'github' AND s.external_id = pr.full_name
LEFT JOIN project_jira_boards pb ON pb.project_id = p.id
{board_join}
-- after the resolved view: this join reads its alias for the project key
LEFT JOIN sources js
       ON js.kind = 'jira'
      AND js.external_id = pb.site || '/' || coalesce({board_key}, pb.jira_project_key)
{where}
GROUP BY p.id, gu.login
ORDER BY p.created_at, p.id
"""

RESOLVED_BOARDS = "public.project_jira_boards_resolved"


def _relation_exists(cur, name):
    """True when this database has that table or view (setup_db --source decides)."""
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", [name])
    row = cur.fetchone()
    return bool(row and row[0])


def _projects_sql(cur):
    if _relation_exists(cur, RESOLVED_BOARDS):
        return PROJECTS.format(
            board_name="b.board_name", board_key="b.jira_project_key",
            board_join=("LEFT JOIN public.project_jira_boards_resolved b "
                        "ON b.project_id = p.id AND b.site = pb.site "
                        "AND b.board_jira_id = pb.board_jira_id"),
            where="{where}",
        )
    return PROJECTS.format(board_name="NULL::text", board_key="NULL::text", board_join="",
                           where="{where}")


def _has_tables(cur):
    cur.execute("SELECT " + " AND ".join(["to_regclass(%s) IS NOT NULL"] * len(TABLES)), TABLES)
    return bool(cur.fetchone()[0])


def ensure_schema(conn):
    """
    Create the projects tables if this database has not seen projects.sql yet. Returns True
    when it ran.

    Safe on every request, like sources.ensure_schema: the file only adds what is missing and
    has no foreign keys into ingested data, so nothing else has to exist first. Without it, a
    database set up before projects answered every request with a 500, and the only other way
    to get the tables was setup_db.py, which also wipes the GitHub data.
    """
    with conn, conn.cursor() as cur:
        if _has_tables(cur):
            return False
        # The panel loads the projects and the addable sources at once. Without the lock, both
        # first requests would create the tables, and one would fail on the duplicate.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('projects.sql'))")
        if _has_tables(cur):
            return False
        cur.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
    return True


class ProjectError(RuntimeError):
    """The request cannot be carried out: unknown project, or a duplicate."""


def _one(cur, query, params=()):
    cur.execute(query, params)
    return cur.fetchone()


def _rows(cur):
    """Project rows as dicts, whatever cursor factory the caller opened."""
    columns = [column[0] for column in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def _row(cur):
    columns = [column[0] for column in cur.description]
    row = cur.fetchone()
    return dict(zip(columns, row)) if row is not None else None


def list_projects(cur, *, owner_email=None):
    """Every project, newest owner first, or only one person's (case-insensitive)."""
    where, params = "", []
    if owner_email:
        where, params = "WHERE lower(p.owner_email) = lower(%s)", [owner_email]
    cur.execute(_projects_sql(cur).format(where=where), params)
    return _rows(cur)


def get_project(cur, project_id):
    """One project, or None."""
    cur.execute(_projects_sql(cur).format(where="WHERE p.id = %s"), [project_id])
    return _row(cur)


def create_project(cur, *, owner_email, slug, name, description=None, owner_id=None):
    """
    Create a project. Raises ProjectError when the slug is taken, so the API can answer 409
    rather than leaking a unique-violation.
    """
    if not owner_email or not owner_email.strip():
        raise ProjectError("A project needs an owner email.")
    if not slug or not slug.strip():
        raise ProjectError("A project needs a slug.")
    if _one(cur, "SELECT 1 FROM projects WHERE slug = %s", [slug.strip()]):
        raise ProjectError(f'A project with the slug "{slug}" already exists.')
    cur.execute(
        """
        INSERT INTO projects (owner_email, owner_id, slug, name, description)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (owner_email.strip(), owner_id, slug.strip(), name.strip(), description),
    )
    return cur.fetchone()[0]


def update_project(cur, project_id, *, name=None, description=None):
    """Rename a project or change its description. None leaves a field as it was."""
    cur.execute(
        """
        UPDATE projects
        SET name = COALESCE(%s, name), description = COALESCE(%s, description),
            updated_at = now()
        WHERE id = %s
        """,
        (name, description, project_id),
    )
    return cur.rowcount > 0


def delete_project(cur, project_id):
    """Delete a project. Its links go with it; the repositories and boards do not."""
    cur.execute("DELETE FROM projects WHERE id = %s", [project_id])
    return cur.rowcount > 0


def add_repository(cur, project_id, full_name):
    """
    Put a repository in a project, by "owner/name". It does not have to be ingested yet: the
    name is the link, and the caller starts the ingestion. Returns whether it was new.
    """
    if not full_name or "/" not in full_name:
        raise ProjectError(f"Not a repository: {full_name!r} (expected owner/name).")
    cur.execute(
        """
        INSERT INTO project_repositories (project_id, full_name) VALUES (%s, %s)
        ON CONFLICT DO NOTHING
        """,
        (project_id, full_name),
    )
    return cur.rowcount > 0


def remove_repository(cur, project_id, full_name):
    cur.execute(
        "DELETE FROM project_repositories WHERE project_id = %s AND lower(full_name) = lower(%s)",
        (project_id, full_name),
    )
    return cur.rowcount > 0


def add_board(cur, project_id, site, board_jira_id, jira_project_key=None):
    """
    Put a Jira board in a project. The board does not have to be ingested: the reference is
    loose, and the resolved view shows it as nameless until it is. `jira_project_key` (e.g.
    "SCRUM") is optional, and lets the project's questions cover that Jira project before the
    board itself has been ingested.
    """
    key = (jira_project_key or "").strip().upper() or None
    cur.execute(
        """
        INSERT INTO project_jira_boards (project_id, site, board_jira_id, jira_project_key)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (project_id, site, board_jira_id) DO UPDATE
            SET jira_project_key = COALESCE(EXCLUDED.jira_project_key,
                                            project_jira_boards.jira_project_key)
        """,
        (project_id, site, board_jira_id, key),
    )
    return cur.rowcount > 0


def remove_board(cur, project_id, site, board_jira_id):
    cur.execute(
        """
        DELETE FROM project_jira_boards
        WHERE project_id = %s AND site = %s AND board_jira_id = %s
        """,
        (project_id, site, board_jira_id),
    )
    return cur.rowcount > 0


def project_scope(cur, project_id):
    """
    What a project means for answering: its repositories, and the Jira projects of its boards.

    A board resolves to a Jira project only once it is ingested (the board carries the link);
    a board that is not in the graph yet contributes nothing, rather than guessing.
    """
    project = get_project(cur, project_id)
    if project is None:
        return None
    repos = [row["full_name"] for row in project["repositories"]]
    projects = []
    if _relation_exists(cur, "jira.boards"):
        cur.execute(
            """
            SELECT DISTINCT jp.site || '/' || jp.key AS jira_project
            FROM project_jira_boards pb
            JOIN jira.boards b ON b.site = pb.site AND b.jira_id = pb.board_jira_id
            JOIN jira.projects jp ON jp.uid = b.project_uid
            WHERE pb.project_id = %s
            ORDER BY jira_project
            """,
            [project_id],
        )
        projects = [row[0] for row in cur.fetchall()]
    # A board names its Jira project directly when the person adding it said so; that is what
    # makes the project's questions cover Jira before the board has been ingested.
    cur.execute(
        """
        SELECT DISTINCT site || '/' || upper(jira_project_key)
        FROM project_jira_boards
        WHERE project_id = %s AND jira_project_key IS NOT NULL
        ORDER BY 1
        """,
        [project_id],
    )
    projects = sorted(set(projects) | {row[0] for row in cur.fetchall()})
    return {"name": project["name"], "repos": repos, "jira_projects": projects}


def available_sources(cur):
    """What can be added to a project: every ingested repository, and every ingested board."""
    cur.execute("SELECT id, full_name FROM repositories ORDER BY full_name")
    repositories = [{"id": row[0], "full_name": row[1]} for row in cur.fetchall()]
    boards = []
    if _relation_exists(cur, "jira.boards"):
        cur.execute(
            """
            SELECT b.site, b.jira_id, b.name, jp.key
            FROM jira.boards b
            LEFT JOIN jira.projects jp ON jp.uid = b.project_uid
            ORDER BY b.site, b.name
            """
        )
        boards = [{"site": row[0], "board_jira_id": row[1], "name": row[2], "project_key": row[3]}
                  for row in cur.fetchall()]
    return {"repositories": repositories, "boards": boards}
