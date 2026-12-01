# Loads normalized Jira records into the 'jira' schema of rag_db (jira_schema.sql).
#
# The records are the ones jira_ingest.py builds (see JIRA_OUTPUT.md), so the export
# to NDJSON and the load into Postgres read Jira exactly the same way. Every write is
# an upsert keyed on (site, Jira id), so re-running an ingestion updates rows in place
# and never duplicates them, and the changelog, comments and worklogs pick up edits.
#
# One JiraLoader per site: the same project key or issue key can exist on two sites,
# and the site is part of every table's key.
#
# Nothing here commits: the caller decides where the transaction boundaries are.
# Nothing here connects either: pass the cursor that is already open.

import re

ACCOUNT_TYPES = ("atlassian", "app", "customer")
STATUS_CATEGORIES = ("new", "indeterminate", "done")

_OFFSET = re.compile(r"([+-]\d{2})(\d{2})$")


class JiraLoadError(RuntimeError):
    """A record cannot be stored, e.g. an issue with no creation time."""


def _int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def timestamp(value):
    """
    Jira writes times as 2026-11-18T12:34:56.000+0000. Postgres wants the offset
    with a colon, and accepts a bare date too. Anything unparseable becomes NULL.
    """
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    return _OFFSET.sub(r"\1:\2", text)


def _account_type(value):
    return value if value in ACCOUNT_TYPES else "unknown"


def _status_category(value):
    """statusCategory.key is new | indeterminate | done; the schema only allows those."""
    text = str(value or "").strip().lower()
    return text if text in STATUS_CATEGORIES else "indeterminate"


class JiraLoader:
    """Writes the records of one Jira site. Counts what it stored."""

    def __init__(self, cur, site):
        self.cur = cur
        self.site = site
        self._projects = {}      # project key -> uid
        self._issues = {}        # issue key -> uid
        self._statuses = {}      # Jira status id -> uid
        self._issue_types = {}   # Jira issue type id -> uid
        self._sprints = {}       # Jira sprint id -> uid
        self.counts = {
            "users": 0, "project": 0, "statuses": 0, "issue_types": 0, "issues": 0,
            "issue_sprints": 0, "boards": 0, "sprints": 0, "issue_comments": 0,
            "issue_changelog": 0, "issue_worklogs": 0, "skipped": 0,
        }

    # -----------------------------------------------------------------
    # Users
    # -----------------------------------------------------------------
    def load_users(self, records):
        """
        Every account referenced by anything written after this call. Must run
        before the rows that point at them: assignee_id and friends are foreign
        keys into jira.users.
        """
        for record in records:
            account_id = record.get("account_id") or record.get("user_key")
            if not account_id:
                continue
            self.cur.execute(
                """
                INSERT INTO jira.users (account_id, display_name, email_address,
                                        account_type, active, time_zone, avatar_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (account_id) DO UPDATE SET
                    display_name  = COALESCE(EXCLUDED.display_name, jira.users.display_name),
                    email_address = COALESCE(EXCLUDED.email_address, jira.users.email_address),
                    account_type  = EXCLUDED.account_type,
                    active        = EXCLUDED.active,
                    time_zone     = COALESCE(EXCLUDED.time_zone, jira.users.time_zone),
                    avatar_url    = COALESCE(EXCLUDED.avatar_url, jira.users.avatar_url)
                """,
                (
                    account_id,
                    record.get("display_name") or account_id,
                    record.get("email"),
                    _account_type(record.get("account_type")),
                    record.get("active") if record.get("active") is not None else True,
                    record.get("time_zone"),
                    record.get("avatar_url"),
                ),
            )
            self.counts["users"] += 1

    # -----------------------------------------------------------------
    # Projects, statuses, issue types
    # -----------------------------------------------------------------
    def load_project(self, record):
        """A project detail record (normalize_project_detail). Returns its uid."""
        project_id = _int(record.get("id"))
        key = record.get("key")
        if project_id is None or not key:
            raise JiraLoadError(f"Jira project without an id or key: {record!r}")
        self.cur.execute(
            """
            INSERT INTO jira.projects (site, jira_id, key, name, description, project_type,
                                       lead_account_id, archived, url)
            VALUES (%s, %s, %s, %s, %s, %s,
                    (SELECT account_id FROM jira.users WHERE account_id = %s), %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                key             = EXCLUDED.key,
                name            = EXCLUDED.name,
                description     = COALESCE(EXCLUDED.description, jira.projects.description),
                project_type    = COALESCE(EXCLUDED.project_type, jira.projects.project_type),
                lead_account_id = COALESCE(EXCLUDED.lead_account_id, jira.projects.lead_account_id),
                archived        = EXCLUDED.archived,
                url             = COALESCE(EXCLUDED.url, jira.projects.url)
            RETURNING uid
            """,
            (
                self.site, project_id, key, record.get("name") or key,
                record.get("description"), record.get("project_type"),
                record.get("lead_account_id"), record.get("archived") or False,
                record.get("url"),
            ),
        )
        uid = self.cur.fetchone()[0]
        self._projects[key] = uid
        self.counts["project"] = 1
        return uid

    def project_uid(self, key):
        if key not in self._projects:
            self.cur.execute(
                "SELECT uid FROM jira.projects WHERE site = %s AND key = %s", (self.site, key)
            )
            row = self.cur.fetchone()
            self._projects[key] = row[0] if row else None
        return self._projects[key]

    def load_status(self, jira_id, name, category, description=None):
        jira_id = _int(jira_id)
        if jira_id is None:
            return None
        self.cur.execute(
            """
            INSERT INTO jira.statuses (site, jira_id, name, category, description)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                name = EXCLUDED.name, category = EXCLUDED.category,
                description = COALESCE(EXCLUDED.description, jira.statuses.description)
            RETURNING uid
            """,
            (self.site, jira_id, name or str(jira_id), _status_category(category), description),
        )
        uid = self.cur.fetchone()[0]
        self._statuses[jira_id] = uid
        self.counts["statuses"] += 1
        return uid

    def load_issue_type(self, jira_id, name, subtask=False, hierarchy_level=None,
                        description=None):
        jira_id = _int(jira_id)
        if jira_id is None:
            return None
        self.cur.execute(
            """
            INSERT INTO jira.issue_types (site, jira_id, name, subtask, hierarchy_level,
                                          description)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                name = EXCLUDED.name, subtask = EXCLUDED.subtask,
                hierarchy_level = COALESCE(EXCLUDED.hierarchy_level,
                                           jira.issue_types.hierarchy_level),
                description = COALESCE(EXCLUDED.description, jira.issue_types.description)
            RETURNING uid
            """,
            (self.site, jira_id, name or str(jira_id), bool(subtask), hierarchy_level,
             description),
        )
        uid = self.cur.fetchone()[0]
        self._issue_types[jira_id] = uid
        self.counts["issue_types"] += 1
        return uid

    # -----------------------------------------------------------------
    # Issues
    # -----------------------------------------------------------------
    def load_issue(self, record):
        """
        One normalized issue. Its project, status and issue type are created as
        needed. Returns the issue's uid, or None when the project is unknown (the
        issue came from a JQL that reached outside the project being ingested).
        """
        issue_id = _int(record.get("id"))
        key = record.get("key")
        project_uid = self.project_uid(record.get("project_key"))
        if issue_id is None or not key:
            raise JiraLoadError(f"Jira issue without an id or key: {record!r}")
        if project_uid is None:
            self.counts["skipped"] += 1
            return None

        created = timestamp(record.get("created")) or timestamp(record.get("updated"))
        if created is None:
            raise JiraLoadError(f"{key} has no creation time, so it cannot be stored.")

        status_uid = None
        if _int(record.get("status_id")) is not None:
            status_uid = self._statuses.get(_int(record["status_id"]))
            if status_uid is None:
                status_uid = self.load_status(
                    record["status_id"], record.get("status"), record.get("status_category_key")
                )

        type_uid = None
        if _int(record.get("type_id")) is not None:
            type_uid = self._issue_types.get(_int(record["type_id"]))
            if type_uid is None:
                type_uid = self.load_issue_type(
                    record["type_id"], record.get("type"), record.get("type_subtask"),
                    record.get("type_hierarchy_level"),
                )

        parent_uid = None
        if record.get("parent_key"):
            parent_uid = self._issues.get(record["parent_key"])
            if parent_uid is None:
                self.cur.execute(
                    "SELECT uid FROM jira.issues WHERE site = %s AND key = %s",
                    (self.site, record["parent_key"]),
                )
                row = self.cur.fetchone()
                parent_uid = row[0] if row else None

        self.cur.execute(
            """
            INSERT INTO jira.issues (site, jira_id, project_uid, key, summary, description,
                                     issue_type_uid, status_uid, priority, resolution,
                                     reporter_id, assignee_id, creator_id, parent_uid,
                                     story_points, labels, components, due_date,
                                     created_at, updated_at, resolved_at, url)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                project_uid    = EXCLUDED.project_uid,
                key            = EXCLUDED.key,
                summary        = EXCLUDED.summary,
                description    = EXCLUDED.description,
                issue_type_uid = EXCLUDED.issue_type_uid,
                status_uid     = EXCLUDED.status_uid,
                priority       = EXCLUDED.priority,
                resolution     = EXCLUDED.resolution,
                reporter_id    = EXCLUDED.reporter_id,
                assignee_id    = EXCLUDED.assignee_id,
                creator_id     = EXCLUDED.creator_id,
                parent_uid     = EXCLUDED.parent_uid,
                story_points   = EXCLUDED.story_points,
                labels         = EXCLUDED.labels,
                components     = EXCLUDED.components,
                due_date       = EXCLUDED.due_date,
                created_at     = EXCLUDED.created_at,
                updated_at     = EXCLUDED.updated_at,
                resolved_at    = EXCLUDED.resolved_at,
                url            = EXCLUDED.url
            RETURNING uid
            """,
            (
                self.site, issue_id, project_uid, key,
                record.get("summary") or key,
                record.get("description"),
                type_uid, status_uid,
                record.get("priority"), record.get("resolution"),
                record.get("reporter"), record.get("assignee"), record.get("creator"),
                parent_uid,
                record.get("story_points"),
                record.get("labels") or [],
                record.get("components") or [],
                record.get("due_date") or None,
                created, timestamp(record.get("updated")),
                timestamp(record.get("resolution_date")), record.get("url"),
            ),
        )
        uid = self.cur.fetchone()[0]
        self._issues[key] = uid
        self.counts["issues"] += 1
        return uid

    def issue_uid(self, key):
        if key not in self._issues:
            self.cur.execute(
                "SELECT uid FROM jira.issues WHERE site = %s AND key = %s", (self.site, key)
            )
            row = self.cur.fetchone()
            self._issues[key] = row[0] if row else None
        return self._issues[key]

    # -----------------------------------------------------------------
    # Comments, changelog, worklogs
    # -----------------------------------------------------------------
    def load_comment(self, record):
        issue_uid = self.issue_uid(record.get("issue_key"))
        comment_id = _int(record.get("id"))
        created = timestamp(record.get("created"))
        if issue_uid is None or comment_id is None or created is None:
            self.counts["skipped"] += 1
            return None
        self.cur.execute(
            """
            INSERT INTO jira.issue_comments (site, jira_id, issue_uid, author_id, body,
                                             created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                issue_uid  = EXCLUDED.issue_uid,
                author_id  = EXCLUDED.author_id,
                body       = EXCLUDED.body,
                created_at = EXCLUDED.created_at,
                updated_at = EXCLUDED.updated_at
            RETURNING uid
            """,
            (
                self.site, comment_id, issue_uid, record.get("author"),
                record.get("body") or "", created, timestamp(record.get("updated")),
            ),
        )
        self.counts["issue_comments"] += 1
        return self.cur.fetchone()[0]

    def load_changelog(self, record):
        """One changed field of one history entry (normalize_changelog yields several)."""
        issue_uid = self.issue_uid(record.get("issue_key"))
        history_id = _int(record.get("id"))
        changed_at = timestamp(record.get("created"))
        if issue_uid is None or history_id is None or changed_at is None:
            self.counts["skipped"] += 1
            return None
        self.cur.execute(
            """
            INSERT INTO jira.issue_changelog (site, history_id, issue_uid, author_id, field,
                                              from_value, to_value, changed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (site, history_id, field) DO UPDATE SET
                issue_uid  = EXCLUDED.issue_uid,
                author_id  = EXCLUDED.author_id,
                from_value = EXCLUDED.from_value,
                to_value   = EXCLUDED.to_value,
                changed_at = EXCLUDED.changed_at
            RETURNING uid
            """,
            (
                self.site, history_id, issue_uid, record.get("author"),
                record.get("field") or "(unknown)",
                record.get("from_string"), record.get("to_string"), changed_at,
            ),
        )
        self.counts["issue_changelog"] += 1
        return self.cur.fetchone()[0]

    def load_worklog(self, record):
        issue_uid = self.issue_uid(record.get("issue_key"))
        worklog_id = _int(record.get("id"))
        seconds = _int(record.get("time_spent_seconds"))
        started = timestamp(record.get("started"))
        if issue_uid is None or worklog_id is None or seconds is None or started is None:
            self.counts["skipped"] += 1
            return None
        self.cur.execute(
            """
            INSERT INTO jira.worklogs (site, jira_id, issue_uid, author_id,
                                       time_spent_seconds, started_at, comment)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                issue_uid          = EXCLUDED.issue_uid,
                author_id          = EXCLUDED.author_id,
                time_spent_seconds = EXCLUDED.time_spent_seconds,
                started_at         = EXCLUDED.started_at,
                comment            = EXCLUDED.comment
            RETURNING uid
            """,
            (
                self.site, worklog_id, issue_uid, record.get("author"), seconds, started,
                record.get("comment"),
            ),
        )
        self.counts["issue_worklogs"] += 1
        return self.cur.fetchone()[0]

    # -----------------------------------------------------------------
    # Agile: boards, sprints, and which issue is in which sprint
    # -----------------------------------------------------------------
    def load_board(self, raw, project_key):
        """A board from /rest/agile/1.0/board. Returns its uid, or None if it cannot be stored."""
        if not isinstance(raw, dict):
            return None
        board_id = _int(raw.get("id"))
        if board_id is None or not raw.get("name"):
            return None
        self.cur.execute(
            """
            INSERT INTO jira.boards (site, jira_id, project_uid, name, type)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                project_uid = EXCLUDED.project_uid,
                name        = EXCLUDED.name,
                type        = EXCLUDED.type
            RETURNING uid
            """,
            (self.site, board_id, self.project_uid(project_key), raw["name"],
             raw.get("type") or "simple"),
        )
        self.counts["boards"] += 1
        return self.cur.fetchone()[0]

    def load_sprint(self, raw, board_uid):
        """A sprint from /rest/agile/1.0/board/{id}/sprint. Returns its uid."""
        if not isinstance(raw, dict) or board_uid is None:
            return None
        sprint_id = _int(raw.get("id"))
        state = (raw.get("state") or "").lower()
        if sprint_id is None or not raw.get("name") or state not in ("future", "active", "closed"):
            return None
        self.cur.execute(
            """
            INSERT INTO jira.sprints (site, jira_id, board_uid, name, state, goal,
                                      start_date, end_date, complete_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (site, jira_id) DO UPDATE SET
                board_uid     = EXCLUDED.board_uid,
                name          = EXCLUDED.name,
                state         = EXCLUDED.state,
                goal          = EXCLUDED.goal,
                start_date    = EXCLUDED.start_date,
                end_date      = EXCLUDED.end_date,
                complete_date = EXCLUDED.complete_date
            RETURNING uid
            """,
            (
                self.site, sprint_id, board_uid, raw["name"], state, raw.get("goal"),
                timestamp(raw.get("startDate")), timestamp(raw.get("endDate")),
                timestamp(raw.get("completeDate")),
            ),
        )
        uid = self.cur.fetchone()[0]
        self._sprints[sprint_id] = uid
        self.counts["sprints"] += 1
        return uid

    def link_issue_sprint(self, issue_uid, sprint_id):
        """
        Link an issue to a sprint. Sprints are only known from the Agile API, so a
        sprint id that was not loaded is skipped: a sprint name alone is not enough
        to invent a row.
        """
        sprint_uid = self._sprints.get(_int(sprint_id))
        if issue_uid is None or sprint_uid is None:
            return False
        self.cur.execute(
            """
            INSERT INTO jira.issue_sprints (issue_uid, sprint_uid) VALUES (%s, %s)
            ON CONFLICT DO NOTHING
            """,
            (issue_uid, sprint_uid),
        )
        self.counts["issue_sprints"] += 1
        return True

    # -----------------------------------------------------------------
    # Sync state
    # -----------------------------------------------------------------
    def mark_synced(self, project_key, resource, when=None):
        """Record that a resource of a project was ingested, for incremental runs."""
        project_uid = self.project_uid(project_key)
        if project_uid is None:
            return None
        self.cur.execute(
            """
            INSERT INTO jira.sync_state (project_uid, resource, last_synced_at)
            VALUES (%s, %s, COALESCE(%s::timestamptz, now()))
            ON CONFLICT (project_uid, resource) DO UPDATE SET
                last_synced_at = EXCLUDED.last_synced_at
            """,
            (project_uid, resource, timestamp(when)),
        )
        return project_uid
