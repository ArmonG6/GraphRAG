"""Loading normalized Jira records into the jira schema (no database)."""

import pytest

from ingestion import jira_ingest, jira_load

SITE = "acme.atlassian.net"


class FakeCursor:
    """Records every statement and hands back the rows the loader expects."""

    def __init__(self, rows=None):
        self.calls = []
        self.rows = list(rows or [])

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    @property
    def last_sql(self):
        return self.calls[-1][0]

    @property
    def last_params(self):
        return self.calls[-1][1]


def loader(rows=None, site=SITE):
    cur = FakeCursor(rows)
    return jira_load.JiraLoader(cur, site), cur


# ---------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------
def user(account_id, name, email=None, **extra):
    return {
        "accountId": account_id,
        "displayName": name,
        "emailAddress": email,
        "active": True,
        "accountType": "atlassian",
        "avatarUrls": {"48x48": f"https://avatar.test/{account_id}"},
        **extra,
    }


def issue(key="PROJ-1", number="10001"):
    return {
        "id": number,
        "key": key,
        "fields": {
            "summary": "Payment webhook retries",
            "description": {"type": "doc", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Retry them."}]},
            ]},
            "issuetype": {"id": "10001", "name": "Task", "subtask": False, "hierarchyLevel": 0},
            "status": {"id": "10002", "name": "In Progress",
                       "statusCategory": {"key": "indeterminate", "name": "In Progress"}},
            "priority": {"name": "High"},
            "created": "2026-01-01T10:00:00.000+0000",
            "updated": "2026-01-02T10:00:00.000+0000",
            "reporter": user("acc-ada", "Ada Lovelace", "ada@example.test"),
            "assignee": user("acc-grace", "Grace Hopper"),
            "labels": ["payments"],
            "components": [{"name": "API"}],
            "parent": {"id": "10000", "key": "PROJ-10"},
            "project": {"id": "1", "key": "PROJ", "name": "Payments"},
            "customfield_10020": [{"id": 7, "name": "Sprint 1"}],
        },
    }


def normalized(raw=None, users=None):
    users = users if users is not None else jira_ingest.UserRegistry()
    return jira_ingest.normalize_issue(raw or issue(), "https://acme.atlassian.net", users,
                                       jira_ingest.JiraFields()), users


def loader_with_project(rows=None, project_uid=1):
    load, cur = loader(rows)
    load._projects["PROJ"] = project_uid
    return load, cur


# ---------------------------------------------------------------------
# Times and enums
# ---------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("2026-01-01T10:00:00.000+0000", "2026-01-01T10:00:00.000+00:00"),
    ("2026-01-01T10:00:00.000Z", "2026-01-01T10:00:00.000+00:00"),
    ("2026-01-01", "2026-01-01"),
    (None, None),
    ("", None),
])
def test_jira_times_are_postgres_points_in_time(raw, expected):
    assert jira_load.timestamp(raw) == expected


def test_an_unknown_status_category_falls_back_to_the_middle_one():
    load, cur = loader(rows=[(5,)])

    load.load_status(1, "Weird", "not-a-category")

    assert cur.last_params[3] == "indeterminate"


def test_an_unknown_account_type_is_stored_as_unknown():
    load, cur = loader()
    load.load_users([{"account_id": "acc-1", "display_name": "Bot", "account_type": "robot"}])

    assert cur.last_params[0] == "acc-1"
    assert cur.last_params[3] == "unknown"


def test_a_user_with_no_active_flag_is_active():
    load, cur = loader()
    load.load_users([{"account_id": "acc-1", "display_name": "Ada", "active": None}])

    assert cur.last_params[4] is True


# ---------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------
def test_a_project_records_its_site_and_takes_the_lead_from_users():
    load, cur = loader(rows=[(4,)])
    load.load_users([user("acc-lead", "Lead")])

    uid = load.load_project({
        "id": "1", "key": "PROJ", "name": "Payments", "description": "Cards",
        "project_type": "software", "lead_account_id": "acc-lead", "archived": False,
        "url": "https://acme.atlassian.net/projects/PROJ",
    })

    assert uid == 4
    # The lead is looked up in jira.users, so a lead we never saw becomes NULL
    # instead of breaking the foreign key.
    assert "SELECT account_id FROM jira.users WHERE account_id = %s" in cur.last_sql
    assert cur.last_params[:6] == (SITE, 1, "PROJ", "Payments", "Cards", "software")


def test_two_sites_can_hold_the_same_project_key():
    first, first_cur = loader(site="acme.atlassian.net")
    second, second_cur = loader(site="oss.atlassian.net")
    record, _ = normalized()

    first._projects["PROJ"] = 1
    second._projects["PROJ"] = 2
    first.cur.rows = [(11,), (22,), None, (10,)]
    second.cur.rows = [(11,), (22,), None, (10,)]
    first.load_issue(record)
    second.load_issue(record)

    assert first_cur.last_params[0] == "acme.atlassian.net"
    assert second_cur.last_params[0] == "oss.atlassian.net"
    assert first_cur.last_params[1] == second_cur.last_params[1] == 10001


# ---------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------
def test_an_issue_is_stored_with_its_normalized_fields():
    # status, issue type, the parent lookup, then the issue itself
    load, cur = loader_with_project(rows=[(11,), (22,), None, (10,)])
    record, _ = normalized()

    assert load.load_issue(record) == 10
    params = cur.last_params
    assert params[:4] == (SITE, 10001, 1, "PROJ-1")
    assert params[4] == "Payment webhook retries"
    assert params[5] == "Retry them."
    assert params[15] == ["payments"]
    assert params[16] == ["API"]
    assert params[18] == "2026-01-01T10:00:00.000+00:00"


def test_an_issue_from_another_project_is_skipped_not_failed():
    """A JQL can reach outside the project, and its project row is never created."""
    load, cur = loader(rows=[None])  # no project row exists
    record, _ = normalized()

    assert load.load_issue(record) is None
    assert load.counts["skipped"] == 1
    assert load.counts["issues"] == 0


def test_a_new_status_and_issue_type_are_created_for_the_first_issue():
    load, cur = loader_with_project(rows=[(11,), (22,), None, (33,)])
    record, _ = normalized()

    load.load_issue(record)

    assert cur.calls[0][1][:3] == (SITE, 10002, "In Progress")
    assert cur.calls[1][1][:2] == (SITE, 10001)
    assert load.counts["statuses"] == 1
    assert load.counts["issue_types"] == 1
    assert cur.last_params[6] == 22   # issue_type_uid (created second)
    assert cur.last_params[7] == 11   # status_uid (created first)


def test_an_issue_without_a_creation_time_is_an_error_not_a_guess():
    load, _ = loader_with_project(rows=[(10,)])  # nothing else is written first
    raw = issue()
    del raw["fields"]["created"]
    del raw["fields"]["updated"]
    record, _ = normalized(raw)

    with pytest.raises(jira_load.JiraLoadError) as error:
        load.load_issue(record)

    assert "PROJ-1" in str(error.value)


def test_the_parent_links_to_an_issue_only_when_it_is_stored():
    load, cur = loader_with_project(rows=[(11,), (22,), None, (10,)])
    record, _ = normalized()

    load.load_issue(record)

    assert cur.last_params[13] is None  # PROJ-10 was never ingested


def test_a_stored_parent_is_linked():
    load, cur = loader_with_project(rows=[(11,), (22,), (10,)])
    load._issues["PROJ-10"] = 9
    record, _ = normalized()

    load.load_issue(record)

    assert cur.last_params[13] == 9


# ---------------------------------------------------------------------
# Comments, changelog, worklogs
# ---------------------------------------------------------------------
def test_comments_are_upserted_per_site_and_comment_id():
    load, cur = loader(rows=[(3,)])
    load._issues["PROJ-1"] = 10
    users = jira_ingest.UserRegistry()
    record = jira_ingest.normalize_comment({
        "id": "500", "author": user("acc-ada", "Ada"), "body": "Fixed",
        "created": "2026-01-03T09:00:00.000+0000", "updated": "2026-01-03T09:00:00.000+0000",
    }, "PROJ-1", users)

    assert load.load_comment(record) == 3
    assert cur.last_params[:5] == (SITE, 500, 10, "acc-ada", "Fixed")
    assert "ON CONFLICT (site, jira_id) DO UPDATE" in cur.last_sql


def test_a_comment_for_an_issue_that_is_not_stored_is_skipped():
    load, cur = loader(rows=[None])
    users = jira_ingest.UserRegistry()
    record = jira_ingest.normalize_comment({
        "id": "500", "body": "Fixed", "created": "2026-01-03T09:00:00.000+0000",
    }, "PROJ-404", users)

    assert load.load_comment(record) is None
    assert load.counts["skipped"] == 1


def test_one_changelog_history_yields_one_row_per_changed_field():
    load, cur = loader(rows=[(1,), (2,)])
    load._issues["PROJ-1"] = 10
    users = jira_ingest.UserRegistry()
    records = jira_ingest.normalize_changelog({
        "id": "900", "author": user("acc-ada", "Ada"),
        "created": "2026-01-04T09:00:00.000+0000",
        "items": [
            {"field": "status", "fromString": "To Do", "toString": "In Progress"},
            {"field": "assignee", "from": None, "to": {"displayName": "Grace"}},
        ],
    }, "PROJ-1", users)

    for record in records:
        load.load_changelog(record)

    assert load.counts["issue_changelog"] == 2
    assert cur.calls[0][1][4] == "status"
    assert cur.calls[0][1][5:7] == ("To Do", "In Progress")
    # The conflict target includes the field, or the second change would overwrite the first.
    assert "ON CONFLICT (site, history_id, field)" in cur.last_sql


def test_a_worklog_without_a_positive_duration_is_skipped():
    load, cur = loader(rows=[(1,)])
    load._issues["PROJ-1"] = 10
    users = jira_ingest.UserRegistry()
    record = jira_ingest.normalize_worklog({
        "id": "77", "started": "2026-01-05T09:00:00.000+0000", "timeSpent": "2h",
        "timeSpentSeconds": 7200,
    }, "PROJ-1", users)
    load.load_worklog(record)

    assert cur.last_params[:6] == (SITE, 77, 10, None, 7200, "2026-01-05T09:00:00.000+00:00")


# ---------------------------------------------------------------------
# Agile: sprints
# ---------------------------------------------------------------------
def test_a_sprint_that_was_not_loaded_is_not_invented_from_a_name():
    load, cur = loader()
    load._issues["PROJ-1"] = 10

    assert load.link_issue_sprint(10, 7) is False
    assert cur.calls == []


def test_a_loaded_sprint_is_linked_to_the_issue():
    load, cur = loader(rows=[(3,)])
    load._boards = {}
    load.load_sprint({"id": "7", "name": "Sprint 1", "state": "active"}, board_uid=2)

    assert load.link_issue_sprint(10, "7") is True
    assert cur.last_params == (10, 3)


def test_a_sprint_with_an_unknown_state_is_skipped():
    load, _ = loader(rows=[(3,)])

    assert load.load_sprint({"id": "7", "name": "Sprint 1", "state": "cancelled"}, 2) is None


def test_a_board_without_a_type_is_stored_as_simple():
    load, cur = loader(rows=[(2,)])
    load._projects["PROJ"] = 1

    load.load_board({"id": "8", "name": "Payments board"}, "PROJ")

    assert cur.last_params == (SITE, 8, 1, "Payments board", "simple")


# ---------------------------------------------------------------------
# Sync state
# ---------------------------------------------------------------------
def test_sync_state_is_per_project_and_resource():
    load, cur = loader(rows=[(1,)])
    load._projects["PROJ"] = 1

    load.mark_synced("PROJ", "issues", "2026-01-06T00:00:00.000+0000")

    assert "ON CONFLICT (project_uid, resource) DO UPDATE" in cur.last_sql
    assert cur.last_params == (1, "issues", "2026-01-06T00:00:00.000+00:00")


def test_an_unknown_project_cannot_be_marked_as_synced():
    load, cur = loader(rows=[None])

    assert load.mark_synced("PROJ", "issues") is None
    assert "INSERT INTO jira.sync_state" not in cur.last_sql
