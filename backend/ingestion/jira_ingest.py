# pip install -r ../requirements.txt
#
# Fetches Jira Cloud issues with their comments, changelog and worklogs, and writes
# them as normalized NDJSON files. It does not touch Postgres: loading these files
# into tables is owned by the schema work. See JIRA_OUTPUT.md for the record shapes
# and the suggested table mapping.
#
# Settings (JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, JIRA_JQL) come from your
# terminal or from backend/.env; the terminal wins.
#
# Run (from this folder):
#   export JIRA_BASE_URL=https://your-domain.atlassian.net
#   export JIRA_EMAIL=you@example.com
#   export JIRA_API_TOKEN=...
#   python jira_ingest.py --project PROJ
#   python jira_ingest.py --jql 'project = PROJ AND updated >= -30d' --limit 50
#   python jira_ingest.py --project PROJ --since 2026-01-01 --out jira_export
#
# Jira Cloud only: descriptions and comments are Atlassian Document Format (ADF),
# which this script flattens to plain text.

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"  # backend/.env

SCHEMA_VERSION = 1
PAGE_SIZE = 100

# Requested on every issue. The three custom fields are appended separately so they
# can be overridden for another Jira site (the ids differ between sites).
DEFAULT_FIELDS = [
    "summary", "description", "issuetype", "status", "resolution", "priority",
    "created", "updated", "resolutiondate", "duedate", "reporter", "assignee",
    "creator", "labels", "components", "fixVersions", "versions", "parent",
    "issuelinks", "timetracking", "project",
]

ENTITIES = (
    "projects", "users", "issues", "issue_comments",
    "issue_changelog", "issue_worklogs",
)


# ---------------------------------------------------------------------
# Settings and helpers
# ---------------------------------------------------------------------
def load_settings():
    """
    Read backend/.env into the environment. Settings already set in the terminal win.
    Called when the script runs, not on import, so tests never pick up real keys.
    """
    load_dotenv(ENV_FILE, override=False)


def clean(s):
    """Postgres TEXT cannot hold NUL bytes, and NDJSON should not either."""
    return s.replace("\x00", "") if isinstance(s, str) else s


def adf_to_text(node):
    """
    Flatten Atlassian Document Format to plain text. API v2 (Jira Server) returns
    strings instead of ADF; those pass through unchanged.
    """
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(child) for child in node)
    if not isinstance(node, dict):
        return ""

    kind = node.get("type")
    attrs = node.get("attrs") or {}
    content = node.get("content") or []

    if kind == "text":
        return node.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind == "mention":
        mention = str(attrs.get("text") or attrs.get("displayName") or "")
        return mention if mention.startswith("@") else "@" + mention
    if kind == "emoji":
        return str(attrs.get("text") or attrs.get("shortName") or "")
    if kind == "inlineCard":
        return str(attrs.get("url") or "")
    if kind == "media":
        return str(attrs.get("alt") or "")
    if kind == "rule":
        return "\n---\n"
    if kind == "codeBlock":
        language = attrs.get("language") or ""
        code = "".join(adf_to_text(child) for child in content)
        return f"\n```{language}\n{code}\n```\n"
    if kind == "blockquote":
        body = "".join(adf_to_text(child) for child in content).strip()
        return "\n" + "\n".join("> " + line for line in body.splitlines()) + "\n"
    if kind == "bulletList":
        return "".join(_list_item(child, "- ") for child in content) + "\n"
    if kind == "orderedList":
        return "".join(
            _list_item(child, f"{number}. ") for number, child in enumerate(content, 1)
        ) + "\n"
    if kind == "tableRow":
        cells = [_table_cell_text(cell) for cell in content]
        return " | ".join(cells) + "\n"
    if kind == "paragraph":
        return "".join(adf_to_text(child) for child in content) + "\n\n"
    if kind == "heading":
        return "".join(adf_to_text(child) for child in content) + "\n\n"

    # doc, listItem, table and anything new: keep the children's text.
    return "".join(adf_to_text(child) for child in content)


def _list_item(node, marker):
    """One list item with nested lines aligned under the marker."""
    body = "".join(adf_to_text(child) for child in (node.get("content") or [])).strip()
    body = body.replace("\n\n", "\n")  # paragraphs inside a list item stay tight
    indent = " " * len(marker)
    lines = body.splitlines() or [""]
    return marker + lines[0] + "".join("\n" + indent + line for line in lines[1:]) + "\n"


def _table_cell_text(cell):
    return " ".join(adf_to_text(cell).split())


def text_of(value):
    """A text field that may be ADF (v3), a plain string (v2) or absent."""
    if value is None:
        return None
    if isinstance(value, str):
        return clean(value.strip()) or None
    text = adf_to_text(value)
    text = clean(text.replace("\xa0", " ")).strip()
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text or None


def name_of(value):
    """Jira wraps names as {name: ...}, {value: ...} or {key: ...}."""
    if isinstance(value, dict):
        return value.get("name") or value.get("value") or value.get("key")
    return value


def string_of(value):
    """Changelog from/to values: strings, numbers or objects."""
    if value is None:
        return None
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        return name_of(value) or json.dumps(value, sort_keys=True, ensure_ascii=False)
    if isinstance(value, list):
        parts = [string_of(item) for item in value]
        return ", ".join(part for part in parts if part) or None
    return str(value)


def number_of(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def browse_url(base_url, issue_key):
    return f"{base_url.rstrip('/')}/browse/{issue_key}"


class UserRegistry:
    """
    Collects everyone mentioned by an issue, comment, changelog or worklog.
    accountId is the stable key; deleted accounts can lack one, so the display
    name is the fallback. A later, fuller mention fills in missing fields.
    """

    def __init__(self):
        self.records = {}

    def add(self, raw):
        if not isinstance(raw, dict):
            return None
        account_id = raw.get("accountId") or raw.get("key")
        display_name = raw.get("displayName") or raw.get("name")
        key = account_id or "name:" + (display_name or "unknown")
        record = self.records.setdefault(key, {
            "user_key": key,
            "schema_version": SCHEMA_VERSION,
        })
        values = {
            "account_id": account_id,
            "display_name": display_name,
            "email": raw.get("emailAddress"),
            "active": raw.get("active"),
            "account_type": raw.get("accountType"),
            "avatar_url": (raw.get("avatarUrls") or {}).get("48x48"),
            "url": raw.get("self"),
        }
        for field, value in values.items():
            if value is not None:
                record[field] = value
        return key

    def sorted_records(self):
        return [self.records[key] for key in sorted(self.records)]


@dataclass(frozen=True)
class JiraFields:
    """Custom field ids differ between Jira sites; override them with env vars."""
    story_points: str = "customfield_10016"
    sprint: str = "customfield_10020"
    epic_link: str = "customfield_10014"

    @classmethod
    def from_env(cls):
        return cls(
            story_points=os.environ.get("JIRA_STORY_POINTS_FIELD") or cls.story_points,
            sprint=os.environ.get("JIRA_SPRINT_FIELD") or cls.sprint,
            epic_link=os.environ.get("JIRA_EPIC_LINK_FIELD") or cls.epic_link,
        )

    def requested(self):
        return [self.story_points, self.sprint, self.epic_link]


# ---------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------
class JiraError(RuntimeError):
    def __init__(self, status, path, detail=""):
        self.status = status
        self.path = path
        message = f"Jira API returned {status} for {path}"
        if detail:
            message += f": {detail}"
        super().__init__(message)


class JiraClient:
    """
    Minimal Jira Cloud REST client. Jira Cloud rate-limits with 429 and
    Retry-After; transient 5xx responses are retried as well.
    """

    def __init__(self, base_url, email, api_token, session=None, timeout=30, retries=4):
        self.base_url = base_url.rstrip("/")
        self.auth = (email, api_token)
        self.session = session or requests.Session()
        self.timeout = timeout
        self.retries = retries

    def _request(self, path, params=None):
        url = f"{self.base_url}{path}"
        response = None
        for attempt in range(self.retries + 1):
            response = self.session.get(
                url,
                params=params or None,
                auth=self.auth,
                headers={"Accept": "application/json"},
                timeout=self.timeout,
            )
            if response.status_code == 429 or 500 <= response.status_code < 600:
                if attempt == self.retries:
                    break
                time.sleep(self._retry_wait(response, attempt))
                continue
            break

        status = response.status_code if response is not None else 0
        if status == 401:
            raise JiraError(status, path, "check JIRA_EMAIL and JIRA_API_TOKEN")
        if status == 403:
            raise JiraError(status, path, "the account cannot read this resource")
        if status == 404:
            raise JiraError(status, path, "not found, or no permission to see it")
        if status >= 400:
            detail = clean((response.text or "")[:300]).strip() if response is not None else ""
            raise JiraError(status, path, detail)
        if response is None:
            raise JiraError(0, path, "no response")
        return response.json()

    @staticmethod
    def _retry_wait(response, attempt):
        retry_after = response.headers.get("Retry-After") if response is not None else None
        try:
            return min(float(retry_after), 60)
        except (TypeError, ValueError):
            return min(2 ** attempt, 30)

    def search_issues(self, jql, fields, limit=None):
        """
        Yield issues from Jira Cloud's cursor-paginated search endpoint.
        The older /rest/api/3/search endpoint was removed from Jira Cloud.
        """
        params = {"jql": jql, "fields": ",".join(fields), "maxResults": PAGE_SIZE}
        next_token = None
        seen = 0
        while True:
            request_params = dict(params)
            if next_token:
                request_params["nextPageToken"] = next_token
            data = self._request("/rest/api/3/search/jql", request_params)
            issues = data.get("issues") or []
            for issue in issues:
                yield issue
                seen += 1
                if limit is not None and seen >= limit:
                    return
            next_token = data.get("nextPageToken")
            if not next_token or data.get("isLast"):
                return

    def issue_subresource(self, issue_key, resource, items_key):
        """Yield comments, changelog entries or worklogs, following startAt/total."""
        path = f"/rest/api/3/issue/{quote(issue_key, safe='')}/{resource}"
        start = 0
        while True:
            data = self._request(path, {"startAt": start, "maxResults": PAGE_SIZE})
            items = data.get(items_key) or []
            yield from items
            start += len(items)
            total = data.get("total")
            if not items or data.get("isLast"):
                return
            if total is not None and start >= total:
                return
            if total is None and len(items) < PAGE_SIZE:
                return

    def comments(self, issue_key):
        return self.issue_subresource(issue_key, "comment", "comments")

    def changelog(self, issue_key):
        return self.issue_subresource(issue_key, "changelog", "values")

    def worklogs(self, issue_key):
        return self.issue_subresource(issue_key, "worklog", "worklogs")


# ---------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------
def normalize_issue(issue, base_url, users, fields):
    f = issue.get("fields") or {}
    project = f.get("project") or {}
    status = f.get("status") or {}
    status_category = status.get("statusCategory") or {}
    time_tracking = f.get("timetracking") or {}

    epic = f.get(fields.epic_link)
    epic_key = epic.get("key") if isinstance(epic, dict) else epic if isinstance(epic, str) else None

    sprints = []
    for sprint in f.get(fields.sprint) or []:
        name = sprint.get("name") if isinstance(sprint, dict) else sprint
        if name and name not in sprints:
            sprints.append(name)

    links = []
    for link in f.get("issuelinks") or []:
        link_type = link.get("type") or {}
        if link.get("outwardIssue"):
            other, direction = link["outwardIssue"], "outward"
        elif link.get("inwardIssue"):
            other, direction = link["inwardIssue"], "inward"
        else:
            continue
        links.append({
            "type": link_type.get("name"),
            "direction": direction,
            "key": other.get("key"),
            "summary": (other.get("fields") or {}).get("summary"),
        })

    key = issue.get("key")
    return {
        "schema_version": SCHEMA_VERSION,
        "id": issue.get("id"),
        "key": key,
        "url": browse_url(base_url, key) if key else issue.get("self"),
        "self": issue.get("self"),
        "project_id": project.get("id"),
        "project_key": project.get("key"),
        "project_name": project.get("name"),
        "summary": clean(f.get("summary")) or None,
        "description": text_of(f.get("description")),
        "type": name_of(f.get("issuetype")),
        "status": name_of(status),
        "status_category": status_category.get("name"),
        "resolution": name_of(f.get("resolution")),
        "resolution_date": f.get("resolutiondate"),
        "priority": name_of(f.get("priority")),
        "created": f.get("created"),
        "updated": f.get("updated"),
        "due_date": f.get("duedate"),
        "reporter": users.add(f.get("reporter")),
        "assignee": users.add(f.get("assignee")),
        "creator": users.add(f.get("creator")),
        "labels": f.get("labels") or [],
        "components": [name_of(c) for c in f.get("components") or []],
        "fix_versions": [name_of(v) for v in f.get("fixVersions") or []],
        "affects_versions": [name_of(v) for v in f.get("versions") or []],
        "parent_key": (f.get("parent") or {}).get("key"),
        "epic_key": epic_key,
        "story_points": number_of(f.get(fields.story_points)),
        "sprints": sprints,
        "time_estimate_seconds": time_tracking.get("originalEstimateSeconds"),
        "time_spent_seconds": time_tracking.get("timeSpentSeconds"),
        "time_remaining_seconds": time_tracking.get("remainingEstimateSeconds"),
        "issue_links": links,
    }


def normalize_project(issue, base_url):
    project = (issue.get("fields") or {}).get("project") or {}
    if not project.get("key"):
        return None
    return {
        "schema_version": SCHEMA_VERSION,
        "id": project.get("id"),
        "key": project.get("key"),
        "name": project.get("name"),
        "project_type": project.get("projectTypeKey"),
        "url": project.get("self") or f"{base_url.rstrip('/')}/projects/{project['key']}",
    }


def normalize_comment(raw, issue_key, users):
    visibility = raw.get("visibility") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "id": raw.get("id"),
        "issue_key": issue_key,
        "author": users.add(raw.get("author")),
        "body": text_of(raw.get("body")),
        "created": raw.get("created"),
        "updated": raw.get("updated"),
        "url": raw.get("self"),
        "visibility_type": visibility.get("type"),
        "visibility_value": visibility.get("value"),
    }


def normalize_changelog(raw, issue_key, users):
    """
    A Jira changelog history can hold several field changes in `items`, so this
    returns one record per change. The natural key is (id, item_index).
    """
    author = users.add(raw.get("author"))
    items = raw.get("items")
    if not items:  # tolerate a flat record, e.g. from a custom export
        items = [{
            "field": raw.get("field"),
            "fieldId": raw.get("fieldId"),
            "fieldtype": raw.get("fieldtype"),
            "from": raw.get("from"),
            "fromString": raw.get("fromString"),
            "to": raw.get("to"),
            "toString": raw.get("toString"),
        }]

    records = []
    for index, item in enumerate(items):
        records.append({
            "schema_version": SCHEMA_VERSION,
            "id": raw.get("id"),
            "item_index": index,
            "issue_key": issue_key,
            "author": author,
            "created": raw.get("created"),
            "field": item.get("field"),
            "field_id": item.get("fieldId"),
            "field_type": item.get("fieldtype"),
            "from": string_of(item.get("from")),
            "from_string": string_of(item.get("fromString")),
            "to": string_of(item.get("to")),
            "to_string": string_of(item.get("toString")),
        })
    return records


def normalize_worklog(raw, issue_key, users):
    visibility = raw.get("visibility") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "id": raw.get("id"),
        "issue_key": issue_key,
        "author": users.add(raw.get("author")),
        "started": raw.get("started"),
        "created": raw.get("created"),
        "updated": raw.get("updated"),
        "time_spent": raw.get("timeSpent"),
        "time_spent_seconds": raw.get("timeSpentSeconds"),
        "comment": text_of(raw.get("comment")),
        "url": raw.get("self"),
        "visibility_type": visibility.get("type"),
        "visibility_value": visibility.get("value"),
    }


# ---------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------
class NdjsonWriter:
    """One NDJSON file per entity, overwritten on each run."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.counts = {entity: 0 for entity in ENTITIES}
        self._files = {
            entity: open(self.directory / f"{entity}.ndjson", "w", encoding="utf-8")
            for entity in ENTITIES
        }

    def write(self, entity, record):
        self._files[entity].write(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        )
        self.counts[entity] += 1

    def close(self):
        for file in self._files.values():
            file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()


def write_manifest(directory, *, base_url, jql, fields, counts, started_at):
    """Write manifest.json last, so its presence means the export finished."""
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "complete": True,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "started_at": started_at,
        "base_url": base_url,
        "jql": jql,
        "requested_fields": fields,
        "counts": counts,
        "files": {entity: f"{entity}.ndjson" for entity in ENTITIES},
    }
    path = Path(directory) / "manifest.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


# ---------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------
def build_jql(project=None, since=None, jql=None):
    """
    Combine the optional JQL, project and updated-since date. Callers supply at
    least one of jql or project; an empty query would export the whole site.
    A user-supplied ORDER BY is moved to the end, after the added clauses.
    """
    if not jql and not project:
        raise ValueError("give --jql or --project")

    filter_jql = (jql or "").strip().rstrip(";").strip()
    order_by = ""
    match = re.search(r"\border\s+by\b", filter_jql, re.IGNORECASE)
    if match:
        order_by = filter_jql[match.start():].strip()
        filter_jql = filter_jql[:match.start()].strip()

    clauses = []
    if filter_jql:
        clauses.append(f"({filter_jql})")
    if project:
        escaped = project.replace("\\", "\\\\").replace('"', '\\"')
        clauses.append(f'project = "{escaped}"')
    if since:
        clauses.append(f'updated >= "{since}"')

    query = " AND ".join(clauses)
    return query + (" " + order_by if order_by else " ORDER BY updated ASC")


def _warn_once(warned, kind, error):
    if kind not in warned:
        print(f"Warning: skipping {kind}: {error}", file=sys.stderr)
        warned.add(kind)


def ingest_jira(client, writer, *, project=None, jql=None, since=None, limit=None,
                include_comments=True, include_changelog=True, include_worklogs=True,
                extra_fields=None):
    """
    Fetch matching issues and write every record. Returns the writer's counts.
    A 403/404 on comments, changelog or worklogs skips that resource with one
    warning, so a restricted project still exports its issues.
    """
    query = build_jql(project=project, since=since, jql=jql)
    fields = JiraFields.from_env()
    requested = list(dict.fromkeys(
        DEFAULT_FIELDS + fields.requested() + list(extra_fields or [])
    ))

    users = UserRegistry()
    projects = {}
    warned = set()
    seen = 0

    print(f"JQL: {query}")
    for issue in client.search_issues(query, requested, limit=limit):
        seen += 1
        key = issue.get("key")
        writer.write("issues", normalize_issue(issue, client.base_url, users, fields))

        project_record = normalize_project(issue, client.base_url)
        if project_record:
            projects[project_record["key"]] = project_record

        sources = (
            ("comments", include_comments, client.comments,
             lambda raw: normalize_comment(raw, key, users)),
            ("changelog", include_changelog, client.changelog,
             lambda raw: normalize_changelog(raw, key, users)),
            ("worklogs", include_worklogs, client.worklogs,
             lambda raw: normalize_worklog(raw, key, users)),
        )
        for name, enabled, fetch, normalize in sources:
            if not enabled:
                continue
            try:
                for raw in fetch(key):
                    records = normalize(raw)
                    if isinstance(records, dict):
                        records = [records]
                    for record in records:
                        writer.write(f"issue_{name}", record)
            except JiraError as error:
                if error.status in (403, 404):
                    _warn_once(warned, name, error)
                else:
                    raise

        if seen % 25 == 0:
            print(f"  ...{seen} issues")

    for key in sorted(projects):
        writer.write("projects", projects[key])
    for record in users.sorted_records():
        writer.write("users", record)

    return writer.counts


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------
def parse_args():
    ap = argparse.ArgumentParser(
        description="Export Jira Cloud issues, comments, changelog and worklogs to NDJSON (no database)."
    )
    ap.add_argument("--project", help='Jira project key, e.g. PROJ (adds project = "PROJ" to the JQL)')
    ap.add_argument("--jql", help="full JQL query; combined with --project and --since when both are given")
    ap.add_argument("--since", help="only issues updated on or after this date, YYYY-MM-DD")
    ap.add_argument("--out", help="output directory (default: jira_export, or JIRA_OUT_DIR)")
    ap.add_argument("--limit", type=int, help="stop after this many issues, for a quick check")
    ap.add_argument("--extra-fields", help="comma-separated Jira field ids to fetch as well")
    ap.add_argument("--no-comments", action="store_true", help="do not fetch comments")
    ap.add_argument("--no-changelog", action="store_true", help="do not fetch changelog entries")
    ap.add_argument("--no-worklogs", action="store_true", help="do not fetch worklogs")
    return ap.parse_args()


def main():
    args = parse_args()
    load_settings()

    missing = [
        name for name in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(
            "Missing " + ", ".join(missing) + ". Set them in backend/.env or your terminal."
        )

    if args.since:
        try:
            dt.date.fromisoformat(args.since)
        except ValueError:
            raise SystemExit("--since must be YYYY-MM-DD")

    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be 1 or more")

    jql = args.jql or os.environ.get("JIRA_JQL")
    if not args.project and not jql:
        raise SystemExit("Give --project or --jql (or set JIRA_JQL); refusing to export the whole site.")

    extra_fields = [
        field.strip()
        for field in (args.extra_fields or os.environ.get("JIRA_EXTRA_FIELDS", "")).split(",")
        if field.strip()
    ]
    out = args.out or os.environ.get("JIRA_OUT_DIR") or "jira_export"
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()

    client = JiraClient(
        os.environ["JIRA_BASE_URL"],
        os.environ["JIRA_EMAIL"],
        os.environ["JIRA_API_TOKEN"],
    )
    try:
        with NdjsonWriter(out) as writer:
            counts = ingest_jira(
                client, writer,
                project=args.project,
                jql=jql,
                since=args.since,
                limit=args.limit,
                include_comments=not args.no_comments,
                include_changelog=not args.no_changelog,
                include_worklogs=not args.no_worklogs,
                extra_fields=extra_fields,
            )
            query = build_jql(project=args.project, since=args.since, jql=jql)
            write_manifest(
                out,
                base_url=client.base_url,
                jql=query,
                fields=list(dict.fromkeys(
                    DEFAULT_FIELDS + JiraFields.from_env().requested() + extra_fields
                )),
                counts=counts,
                started_at=started_at,
            )
    except JiraError as error:
        raise SystemExit(str(error))

    print(
        f"Done: {counts['issues']} issues, {counts['issue_comments']} comments, "
        f"{counts['issue_changelog']} changelog entries, "
        f"{counts['issue_worklogs']} worklogs -> {Path(out).resolve()}"
    )


if __name__ == "__main__":
    main()
