"""Jira ingestion: client pagination, normalization and NDJSON output (no database)."""

import json

import pytest

from ingestion import jira_ingest


# ---------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------
def adf_paragraph(value):
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": value}]},
    ]}


def user(account_id, name, email=None):
    return {
        "accountId": account_id,
        "displayName": name,
        "emailAddress": email,
        "active": True,
        "accountType": "atlassian",
        "avatarUrls": {"48x48": f"https://avatar.test/{account_id}"},
        "self": f"https://acme.atlassian.net/rest/api/3/user?accountId={account_id}",
    }


def issue(key="PROJ-1", number="10001"):
    return {
        "id": number,
        "key": key,
        "self": f"https://acme.atlassian.net/rest/api/3/issue/{number}",
        "fields": {
            "summary": "Payment webhook retries",
            "description": adf_paragraph("Retry failed webhooks."),
            "issuetype": {"name": "Task"},
            "status": {"name": "In Progress", "statusCategory": {"name": "In Progress"}},
            "resolution": None,
            "resolutiondate": None,
            "priority": {"name": "High"},
            "created": "2026-01-01T10:00:00.000+0000",
            "updated": "2026-01-02T10:00:00.000+0000",
            "duedate": "2026-02-01",
            "reporter": user("acc-ada", "Ada Lovelace", "ada@example.test"),
            "assignee": user("acc-grace", "Grace Hopper"),
            "creator": user("acc-ada", "Ada Lovelace", "ada@example.test"),
            "labels": ["payments", "reliability"],
            "components": [{"name": "API"}],
            "fixVersions": [{"name": "1.2"}],
            "versions": [{"name": "1.1"}],
            "parent": {"key": "PROJ-10"},
            "issuelinks": [{
                "type": {"name": "Blocks"},
                "outwardIssue": {"key": "PROJ-9", "fields": {"summary": "Release"}},
            }],
            "timetracking": {
                "originalEstimateSeconds": 7200,
                "timeSpentSeconds": 3600,
                "remainingEstimateSeconds": 3600,
            },
            "project": {
                "id": "1",
                "key": "PROJ",
                "name": "Payments",
                "projectTypeKey": "software",
                "self": "https://acme.atlassian.net/rest/api/3/project/1",
            },
            "customfield_10016": 5,
            "customfield_10020": [{"name": "Sprint 1"}, {"name": "Sprint 1"}, {"name": "Sprint 2"}],
            "customfield_10014": {"key": "PROJ-2"},
        },
    }


class FakeClient:
    base_url = "https://acme.atlassian.net"

    def __init__(self, issues, comments=None, changelog=None, worklogs=None, failures=None):
        self.issues = issues
        self.comments_by_key = comments or {}
        self.changelog_by_key = changelog or {}
        self.worklogs_by_key = worklogs or {}
        self.failures = failures or {}
        self.queries = []

    def search_issues(self, jql, fields, limit=None):
        self.queries.append((jql, fields))
        for item in self.issues[:limit]:
            yield item

    def _items(self, kind, key):
        if kind in self.failures:
            raise jira_ingest.JiraError(403, f"/issue/{key}/{kind}")
        return self.__dict__[f"{kind}_by_key"].get(key, [])

    def comments(self, key):
        yield from self._items("comments", key)

    def changelog(self, key):
        yield from self._items("changelog", key)

    def worklogs(self, key):
        yield from self._items("worklogs", key)


def read_ndjson(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------
def test_issue_is_normalized_with_users_projects_and_custom_fields():
    users = jira_ingest.UserRegistry()
    record = jira_ingest.normalize_issue(issue(), "https://acme.atlassian.net", users,
                                         jira_ingest.JiraFields())

    assert record["key"] == "PROJ-1"
    assert record["url"] == "https://acme.atlassian.net/browse/PROJ-1"
    assert record["description"] == "Retry failed webhooks."
    assert record["project_key"] == "PROJ"
    assert record["status"] == "In Progress"
    assert record["status_category"] == "In Progress"
    assert record["reporter"] == "acc-ada"
    assert record["assignee"] == "acc-grace"
    assert record["components"] == ["API"]
    assert record["fix_versions"] == ["1.2"]
    assert record["affects_versions"] == ["1.1"]
    assert record["parent_key"] == "PROJ-10"
    assert record["epic_key"] == "PROJ-2"
    assert record["story_points"] == 5
    assert record["sprints"] == ["Sprint 1", "Sprint 2"]
    assert record["time_spent_seconds"] == 3600
    assert record["issue_links"] == [{
        "type": "Blocks", "direction": "outward", "key": "PROJ-9", "summary": "Release",
    }]

    # The reporter and creator are the same person, and must be stored once.
    assert [u["user_key"] for u in users.sorted_records()] == ["acc-ada", "acc-grace"]
    assert users.sorted_records()[0]["email"] == "ada@example.test"


def test_missing_fields_do_not_crash_normalization():
    users = jira_ingest.UserRegistry()
    record = jira_ingest.normalize_issue({"id": "1", "key": "PROJ-1"}, "https://x.test", users,
                                         jira_ingest.JiraFields())
    assert record["key"] == "PROJ-1"
    assert record["summary"] is None
    assert record["labels"] == []
    assert record["issue_links"] == []
    assert record["sprints"] == []
    assert users.sorted_records() == []


def test_deleted_user_without_account_id_uses_display_name_as_key():
    users = jira_ingest.UserRegistry()
    key = users.add({"displayName": "Deleted user"})
    assert key == "name:Deleted user"
    assert users.sorted_records()[0]["display_name"] == "Deleted user"


def test_comment_changelog_and_worklog_are_normalized():
    users = jira_ingest.UserRegistry()
    comment = jira_ingest.normalize_comment({
        "id": "c1", "author": user("acc-ada", "Ada"), "body": adf_paragraph("Looks good"),
        "created": "2026-01-01", "updated": "2026-01-01",
        "visibility": {"type": "role", "value": "Developers"},
    }, "PROJ-1", users)
    change = jira_ingest.normalize_changelog({
        "id": "h1", "author": user("acc-grace", "Grace"), "created": "2026-01-02",
        "items": [{
            "field": "status", "fieldtype": "jira", "fieldId": "status",
            "from": "1", "fromString": "To Do", "to": "2", "toString": "In Progress",
        }],
    }, "PROJ-1", users)
    worklog = jira_ingest.normalize_worklog({
        "id": "w1", "author": user("acc-grace", "Grace"), "started": "2026-01-03",
        "timeSpent": "1h", "timeSpentSeconds": 3600, "comment": "Investigated",
    }, "PROJ-1", users)

    assert comment["author"] == "acc-ada"
    assert comment["body"] == "Looks good"
    assert comment["visibility_type"] == "role"
    assert change[0]["item_index"] == 0
    assert change[0]["from_string"] == "To Do"
    assert change[0]["to_string"] == "In Progress"
    assert worklog["time_spent_seconds"] == 3600
    assert worklog["comment"] == "Investigated"


def test_one_changelog_history_can_hold_several_field_changes():
    users = jira_ingest.UserRegistry()
    records = jira_ingest.normalize_changelog({
        "id": "h1", "author": user("acc-grace", "Grace"),
        "items": [
            {"field": "status", "fromString": "To Do", "toString": "In Progress"},
            {"field": "assignee", "fromString": None, "toString": "Grace Hopper"},
        ],
    }, "PROJ-1", users)

    assert [record["field"] for record in records] == ["status", "assignee"]
    assert [record["item_index"] for record in records] == [0, 1]
    assert [record["id"] for record in records] == ["h1", "h1"]


# ---------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------
def test_ingest_writes_one_file_per_entity_and_final_users(tmp_path):
    client = FakeClient(
        [issue()],
        comments={"PROJ-1": [{
            "id": "c1", "author": user("acc-ada", "Ada"), "body": adf_paragraph("Thanks"),
        }]},
        changelog={"PROJ-1": [{
            "id": "h1", "author": user("acc-grace", "Grace"),
            "items": [{"field": "status", "fromString": "To Do", "toString": "In Progress"}],
        }]},
        worklogs={"PROJ-1": [{
            "id": "w1", "author": user("acc-grace", "Grace"),
            "timeSpent": "1h", "timeSpentSeconds": 3600,
        }]},
    )

    with jira_ingest.NdjsonWriter(tmp_path) as writer:
        counts = jira_ingest.ingest_jira(client, writer, project="PROJ")

    assert counts == {
        "projects": 1, "users": 2, "issues": 1, "issue_comments": 1,
        "issue_changelog": 1, "issue_worklogs": 1,
    }
    assert client.queries[0][0] == 'project = "PROJ" ORDER BY updated ASC'

    for entity in jira_ingest.ENTITIES:
        assert (tmp_path / f"{entity}.ndjson").is_file()

    assert read_ndjson(tmp_path / "issues.ndjson")[0]["key"] == "PROJ-1"
    assert read_ndjson(tmp_path / "issue_comments.ndjson")[0]["issue_key"] == "PROJ-1"
    assert read_ndjson(tmp_path / "issue_changelog.ndjson")[0]["field"] == "status"
    assert read_ndjson(tmp_path / "issue_worklogs.ndjson")[0]["time_spent_seconds"] == 3600
    assert read_ndjson(tmp_path / "projects.ndjson")[0]["key"] == "PROJ"


def test_subresource_permission_error_skips_only_that_resource(tmp_path, capsys):
    client = FakeClient([issue()], failures={"changelog"})

    with jira_ingest.NdjsonWriter(tmp_path) as writer:
        counts = jira_ingest.ingest_jira(client, writer, project="PROJ")

    assert counts["issues"] == 1
    assert counts["issue_changelog"] == 0
    assert "skipping changelog" in capsys.readouterr().err


def test_manifest_is_written_last_and_records_the_contract(tmp_path):
    jira_ingest.write_manifest(
        tmp_path,
        base_url="https://acme.atlassian.net",
        jql='project = "PROJ"',
        fields=["summary"],
        counts={"issues": 1},
        started_at="2026-01-01T00:00:00+00:00",
    )

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is True
    assert manifest["counts"] == {"issues": 1}
    assert manifest["files"]["issues"] == "issues.ndjson"
    assert not (tmp_path / "manifest.json.tmp").exists()


def test_custom_field_ids_can_be_overridden_for_another_site(monkeypatch):
    monkeypatch.setenv("JIRA_STORY_POINTS_FIELD", "customfield_20001")
    monkeypatch.setenv("JIRA_SPRINT_FIELD", "customfield_20002")
    monkeypatch.setenv("JIRA_EPIC_LINK_FIELD", "customfield_20003")

    assert jira_ingest.JiraFields.from_env().requested() == [
        "customfield_20001", "customfield_20002", "customfield_20003",
    ]


# ---------------------------------------------------------------------
# JQL
# ---------------------------------------------------------------------
def test_jql_combines_project_since_and_custom_query():
    query = jira_ingest.build_jql(project="PROJ", since="2026-01-01", jql='status != Done')
    assert query == '(status != Done) AND project = "PROJ" AND updated >= "2026-01-01" ORDER BY updated ASC'


def test_jql_keeps_an_explicit_order_by():
    query = jira_ingest.build_jql(jql="project = PROJ ORDER BY created DESC")
    assert query == "(project = PROJ) ORDER BY created DESC"


def test_jql_moves_an_explicit_order_by_after_the_added_clauses():
    query = jira_ingest.build_jql(
        project="PROJ", since="2026-01-01", jql="status != Done ORDER BY created DESC"
    )
    assert query == (
        '(status != Done) AND project = "PROJ" AND updated >= "2026-01-01" '
        "ORDER BY created DESC"
    )


def test_jql_requires_a_project_or_query():
    with pytest.raises(ValueError, match="--jql or --project"):
        jira_ingest.build_jql(since="2026-01-01")


# ---------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def client_with(responses):
    session = FakeSession(responses)
    return jira_ingest.JiraClient(
        "https://acme.atlassian.net/", "me@example.test", "token", session=session
    ), session


def test_search_follows_next_page_token():
    client, session = client_with([
        FakeResponse(payload={"issues": [{"key": "PROJ-1"}], "nextPageToken": "next"}),
        FakeResponse(payload={"issues": [{"key": "PROJ-2"}], "isLast": True}),
    ])

    keys = [item["key"] for item in client.search_issues("project = PROJ", ["summary"])]

    assert keys == ["PROJ-1", "PROJ-2"]
    assert "nextPageToken" not in session.calls[0][1]["params"]
    assert session.calls[1][1]["params"]["nextPageToken"] == "next"
    assert session.calls[1][1]["params"]["fields"] == "summary"


def test_search_stops_at_the_limit():
    client, _ = client_with([
        FakeResponse(payload={"issues": [{"key": "PROJ-1"}, {"key": "PROJ-2"}], "nextPageToken": "next"}),
    ])
    keys = [item["key"] for item in client.search_issues("project = PROJ", ["summary"], limit=1)]
    assert keys == ["PROJ-1"]


def test_subresource_walks_start_at_and_total():
    client, session = client_with([
        FakeResponse(payload={"comments": [{"id": "c1"}], "total": 2}),
        FakeResponse(payload={"comments": [{"id": "c2"}], "total": 2, "isLast": True}),
    ])

    comments = list(client.comments("PROJ-1"))

    assert [c["id"] for c in comments] == ["c1", "c2"]
    assert session.calls[0][1]["params"]["startAt"] == 0
    assert session.calls[1][1]["params"]["startAt"] == 1


def test_worklogs_use_the_worklogs_response_key():
    client, _ = client_with([
        FakeResponse(payload={"worklogs": [{"id": "w1"}], "total": 1}),
    ])

    assert [worklog["id"] for worklog in client.worklogs("PROJ-1")] == ["w1"]


def test_rate_limit_is_retried_after_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr(jira_ingest.time, "sleep", sleeps.append)
    client, session = client_with([
        FakeResponse(status_code=429, headers={"Retry-After": "0"}),
        FakeResponse(payload={"ok": True}),
    ])

    assert client._request("/rest/api/3/search/jql") == {"ok": True}
    assert sleeps == [0.0]
    assert len(session.calls) == 2


def test_authentication_error_explains_which_settings_to_check():
    client, _ = client_with([FakeResponse(status_code=401)])
    with pytest.raises(jira_ingest.JiraError, match="JIRA_EMAIL and JIRA_API_TOKEN"):
        client._request("/rest/api/3/search/jql")
