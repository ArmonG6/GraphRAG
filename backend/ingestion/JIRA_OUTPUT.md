# Jira export records

`jira_ingest.py` fetches Jira Cloud data into normalized records. By default they go into
the `jira` schema (see `jira_load.py`); with `--export DIR` they are also written as
**NDJSON**: one JSON object per line, one file per record type, plus `manifest.json`, and
`--export-only DIR` writes the files without touching Postgres.

The same records feed both paths, so this document is the contract for the files *and* for
the database: a field added here is a field the loader can store.

Every record has `schema_version` (`1` for now). Re-running the export overwrites the
files in `--out`; it is a full snapshot, not an incremental feed. `manifest.json` is
written **last**, so its presence means the export finished. If it is missing, treat
the files as partial.

## Files and natural keys

| File | One record per | Natural key | References |
|------|----------------|-------------|------------|
| `projects.ndjson` | Jira project | `key` | — |
| `users.ndjson` | Jira account | `user_key` (`account_id` when present) | — |
| `issues.ndjson` | issue | `key` (`PROJ-123`) | `project_key`, `reporter`/`assignee`/`creator` → `users.user_key`, `parent_key`/`epic_key` → `issues.key` |
| `issue_comments.ndjson` | comment | `id` | `issue_key`, `author` → `users.user_key` |
| `issue_changelog.ndjson` | field change | `id`, `item_index` | `issue_key`, `author` → `users.user_key` |
| `issue_worklogs.ndjson` | worklog | `id` | `issue_key`, `author` → `users.user_key` |

A loader should upsert on the natural key. Jira ids are strings; do not cast them to
integers in case a site uses non-numeric ids. `user_key` is the accountId for normal
accounts and `name:<displayName>` for deleted accounts that no longer have one.

## Suggested graph mapping

Only a suggestion for the graph loader, matching the existing `(:User)` nodes:

```
(:Project)<-[:IN]-(:Issue)-[:REPORTED_BY]->(:User)
(:Issue)-[:ASSIGNED_TO]->(:User)
(:Issue)-[:CREATED_BY]->(:User)
(:Issue)-[:PARENT_OF]->(:Issue)          issues.parent_key
(:Issue)-[:PART_OF_EPIC]->(:Issue)       issues.epic_key
(:Issue)-[:LINKS {type, direction}]->(:Issue)
(:User)-[:COMMENTED_ON {created}]->(:Issue)     issue_comments
(:User)-[:CHANGED {created, field}]->(:Issue)    issue_changelog
(:User)-[:LOGGED_WORK {started, seconds}]->(:Issue)  issue_worklogs
```

Comments, changelog and worklogs can also stay Postgres-only; they are the main
evidence of who worked on what.

## Record fields

### projects.ndjson

`id`, `key`, `name`, `project_type`, `url`.

### users.ndjson

`user_key`, `account_id`, `display_name`, `email`, `active`, `account_type`,
`avatar_url`, `url`.

`email` is absent when the Jira privacy setting hides it. Users are collected from
every issue, comment, changelog entry and worklog, so no extra user-search API calls
are made.

### issues.ndjson

| Field | Notes |
|-------|-------|
| `id`, `key`, `url`, `self` | Jira's numeric id, human key, browse URL, REST URL |
| `project_id`, `project_key`, `project_name` | |
| `summary`, `description` | description is plain text, flattened from ADF |
| `type`, `status`, `status_category`, `resolution`, `resolution_date`, `priority` | names |
| `type_id`, `type_subtask`, `type_hierarchy_level`, `status_id`, `status_category_key` | Jira's ids and keys, for the `jira` tables (names alone are not enough to key them) |
| `created`, `updated`, `due_date` | Jira timestamps as returned (ISO 8601 with offset) |
| `reporter`, `assignee`, `creator` | `users.user_key`, nullable |
| `labels`, `components`, `fix_versions`, `affects_versions` | arrays of strings |
| `parent_key`, `parent_id`, `epic_key` | issue keys and id, nullable |
| `story_points` | number, nullable |
| `sprints`, `sprint_ids` | sprint names, and the ids that link to `jira.sprints` |
| `time_estimate_seconds`, `time_spent_seconds`, `time_remaining_seconds` | integers |
| `issue_links` | `[{type, direction: outward\|inward, key, summary}]` |

### issue_comments.ndjson

`id`, `issue_key`, `author`, `body` (plain text), `created`, `updated`, `url`,
`visibility_type`, `visibility_value`.

### issue_changelog.ndjson

One record per changed field. Jira returns *histories* that can contain several field
changes in one `items` array, so records share the history `id`, `created` and `author`
and are distinguished by `item_index`. The natural key is `(id, item_index)`.

`id`, `item_index`, `issue_key`, `author`, `created`, `field`, `field_id`, `field_type`,
`from`, `from_string`, `to`, `to_string`.

`from`/`to` are the raw Jira ids (often numeric strings); `from_string`/`to_string`
are the human values shown in the issue history ("To Do" → "In Progress"). The
latter are what an LLM summary should read.

### issue_worklogs.ndjson

`id`, `issue_key`, `author`, `started`, `created`, `updated`, `time_spent`,
`time_spent_seconds`, `comment`, `url`, `visibility_type`, `visibility_value`.

## manifest.json

```json
{
  "schema_version": 1,
  "complete": true,
  "generated_at": "2026-11-04T12:00:00+00:00",
  "started_at": "2026-11-04T11:59:00+00:00",
  "base_url": "https://your-domain.atlassian.net",
  "jql": "project = \"PROJ\" ORDER BY updated ASC",
  "requested_fields": ["summary", "description", "..."],
  "counts": {"issues": 120, "issue_comments": 430, "users": 18, "...": 0},
  "files": {"issues": "issues.ndjson", "...": "..."}
}
```

## Custom fields

The ids differ between Jira sites. The defaults are the common ones:

| Setting | Default | Used for |
|---------|---------|----------|
| `JIRA_STORY_POINTS_FIELD` | `customfield_10016` | `issues.story_points` |
| `JIRA_SPRINT_FIELD` | `customfield_10020` | `issues.sprints` |
| `JIRA_EPIC_LINK_FIELD` | `customfield_10014` | `issues.epic_key` |

Add any other field ids with `--extra-fields` or `JIRA_EXTRA_FIELDS`; they are fetched
but not normalized, so a loader that needs them must extend this script.

## Privacy

Comments and worklogs with a visibility restriction are still exported, together with
`visibility_type` and `visibility_value`, because the API account can read them. Do not
publish the export: it can contain internal discussion and time tracking. `users.email`
is only present when Jira exposes it.
