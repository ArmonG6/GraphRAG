"""Several Jira sites, and the sources registry (sources.py, sources.sql)."""

import pytest

from ingestion import sources

ACME = {
    "JIRA_ACME_BASE_URL": "https://acme.atlassian.net",
    "JIRA_ACME_EMAIL": "dev@acme.com",
    "JIRA_ACME_API_TOKEN": "acme-token",
    "JIRA_ACME_PROJECTS": "scrum, ENG",
    "JIRA_OSS_BASE_URL": "https://oss.atlassian.net",
    "JIRA_OSS_EMAIL": "dev@oss.example",
    "JIRA_OSS_API_TOKEN": "oss-token",
    "JIRA_OSS_PROJECTS": "ENG",
}


# ---------------------------------------------------------------------
# Site settings
# ---------------------------------------------------------------------
def test_each_alias_has_its_own_settings():
    env = dict(ACME, JIRA_SITES="acme,oss")
    sites = sources.jira_sites_from_env(env)

    assert [site.alias for site in sites] == ["acme", "oss"]
    assert [site.host for site in sites] == ["acme.atlassian.net", "oss.atlassian.net"]
    assert [site.api_token for site in sites] == ["acme-token", "oss-token"]
    assert sites[0].projects == ("scrum", "ENG")  # kept as written; compared case-insensitively


def test_a_site_with_a_missing_setting_is_named_in_the_error():
    env = dict(ACME, JIRA_SITES="acme,oss")
    del env["JIRA_OSS_API_TOKEN"]

    with pytest.raises(sources.SourceConfigError) as error:
        sources.jira_sites_from_env(env)

    assert "JIRA_OSS_API_TOKEN" in str(error.value)
    assert "acme" not in str(error.value)


def test_the_token_never_ends_up_in_a_repr():
    site = sources.jira_sites_from_env(dict(ACME, JIRA_SITES="acme"))[0]

    assert "acme-token" not in repr(site)


def test_a_single_site_can_still_be_configured_the_old_way():
    sites = sources.jira_sites_from_env({
        "JIRA_BASE_URL": "https://solo.atlassian.net",
        "JIRA_EMAIL": "dev@solo.example",
        "JIRA_API_TOKEN": "solo-token",
        "JIRA_PROJECTS": "SOLO",
    })

    assert [(s.alias, s.host, s.projects) for s in sites] == [
        ("default", "solo.atlassian.net", ("SOLO",))
    ]


def test_no_jira_settings_means_no_sites():
    assert sources.jira_sites_from_env({}) == []


def test_the_host_drops_the_scheme_a_path_and_the_case():
    assert sources.site_host("https://Acme.Atlassian.net/") == "acme.atlassian.net"
    assert sources.site_host("acme.atlassian.net") == "acme.atlassian.net"


# ---------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------
def sites():
    return sources.jira_sites_from_env(dict(ACME, JIRA_SITES="acme,oss"))


def test_a_target_can_name_the_site():
    site, project = sources.resolve_jira_target("oss/eng", sites())

    assert (site.alias, project) == ("oss", "ENG")


def test_a_bare_project_is_only_resolved_when_one_site_has_it():
    site, project = sources.resolve_jira_target("SCRUM", sites())

    assert (site.alias, project) == ("acme", "SCRUM")


def test_a_bare_project_on_two_sites_is_refused_rather_than_guessed():
    with pytest.raises(sources.SourceConfigError) as error:
        sources.resolve_jira_target("ENG", sites())

    assert "acme/ENG" in str(error.value)
    assert "oss/ENG" in str(error.value)


def test_an_unknown_site_lists_the_configured_ones():
    with pytest.raises(sources.SourceConfigError) as error:
        sources.resolve_jira_target("nope/SCRUM", sites())

    assert "acme, oss" in str(error.value)


def test_a_project_not_listed_still_works_when_the_site_is_named():
    site, project = sources.resolve_jira_target("oss/SOLO", sites())

    assert (site.alias, project) == ("oss", "SOLO")


def test_a_site_alone_means_all_of_its_projects():
    targets = sources.jira_targets(["acme"], sites())

    assert [(s.alias, p) for s, p in targets] == [("acme", "SCRUM"), ("acme", "ENG")]


def test_repeated_targets_are_not_ingested_twice():
    targets = sources.jira_targets(["acme/SCRUM", "SCRUM", "acme/scrum"], sites())

    assert [(s.alias, p) for s, p in targets] == [("acme", "SCRUM")]


def test_no_target_means_every_listed_project_of_every_site():
    targets = sources.jira_targets([], sites())

    assert [(s.alias, p) for s, p in targets] == [
        ("acme", "SCRUM"), ("acme", "ENG"), ("oss", "ENG"),
    ]


def test_nothing_to_ingest_says_how_to_configure_it():
    bare = dict(ACME, JIRA_SITES="acme")
    del bare["JIRA_ACME_PROJECTS"]

    with pytest.raises(sources.SourceConfigError) as error:
        sources.jira_targets([], sources.jira_sites_from_env(bare))

    assert "JIRA_<SITE>_PROJECTS" in str(error.value)


# ---------------------------------------------------------------------
# Source ids
# ---------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("acme/scrumbler", "acme/scrumbler"),
    ("https://github.com/acme/scrumbler", "acme/scrumbler"),
    ("github.com/acme/scrumbler/", "acme/scrumbler"),
])
def test_a_repository_can_be_named_by_url(raw, expected):
    assert sources.github_id(raw) == expected


def test_a_repository_without_an_owner_is_refused():
    with pytest.raises(sources.SourceConfigError):
        sources.github_id("scrumbler")


def test_a_jira_source_is_the_site_and_the_project():
    site = sources.jira_sites_from_env(dict(ACME, JIRA_SITES="acme"))[0]

    assert sources.jira_id(site, "scrum") == "acme.atlassian.net/SCRUM"
    assert sources.jira_id("acme.atlassian.net", "ENG") == "acme.atlassian.net/ENG"


# ---------------------------------------------------------------------
# Registry writes (no database: the cursor only records the calls)
# ---------------------------------------------------------------------
class FakeCursor:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = list(rows or [])
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    @property
    def last_sql(self):
        return self.calls[-1][0]

    @property
    def last_params(self):
        return self.calls[-1][1]


def test_upsert_source_records_the_site_and_project():
    cur = FakeCursor(rows=[(7,)])

    assert sources.upsert_source(cur, "jira", "acme.atlassian.net/SCRUM",
                                 label="SCRUM (acme)", site="acme.atlassian.net",
                                 project_key="SCRUM") == 7
    sql, params = cur.calls[-1]
    assert "INSERT INTO sources" in sql
    assert "ON CONFLICT (kind, external_id) DO UPDATE" in sql
    assert params[:5] == ("jira", "acme.atlassian.net/SCRUM", "SCRUM (acme)",
                          "acme.atlassian.net", "SCRUM")


def test_upsert_source_keeps_a_selection_it_was_not_given():
    """Re-running ingestion must not re-select a source the user turned off."""
    cur = FakeCursor(rows=[(1,), (1,)])
    sources.upsert_source(cur, "github", "acme/scrumbler")

    assert cur.last_params[-1] is None  # COALESCE(%s, sources.selected)

    sources.upsert_source(cur, "github", "acme/scrumbler", selected=False)
    assert cur.last_params[-1] is False


def test_record_sync_keeps_the_last_success_time_on_failure():
    cur = FakeCursor()
    sources.record_sync(cur, 3, error="403 for /rest/api/3/search/jql")

    sql, params = cur.calls[-1]
    assert "CASE WHEN %s IS NULL" in sql
    assert params == ("403 for /rest/api/3/search/jql",) * 2 + (3,)

    sources.record_sync(cur, 3)
    assert cur.last_params[0] is None


def test_set_selected_only_touches_the_named_sources():
    cur = FakeCursor()
    cur.rowcount = 2

    assert sources.set_selected(cur, "jira", ["a.atlassian.net/X", "a.atlassian.net/Y"], False) == 2
    sql, params = cur.calls[-1]
    assert params == (False, "jira", ["a.atlassian.net/X", "a.atlassian.net/Y"])


def test_set_selected_with_nothing_to_do_skips_the_query():
    cur = FakeCursor()
    assert sources.set_selected(cur, "jira", [], True) == 0
    assert cur.calls == []


def test_list_sources_can_ask_for_the_selected_ones_only():
    cur = FakeCursor(rows=[(1, "github", "acme/x", None, None, None, True, None, None)])

    rows = sources.list_sources(cur, selected=True)

    assert "WHERE selected = %s" in cur.calls[-1][0]
    assert rows[0]["external_id"] == "acme/x"
    assert rows[0]["selected"] is True


def test_the_registry_file_is_never_destructive():
    text = sources.SCHEMA_FILE.read_text(encoding="utf-8")

    assert "DROP TABLE" not in text.upper()
    assert "DROP VIEW" not in text.upper()
    assert "CREATE TABLE IF NOT EXISTS sources" in text
