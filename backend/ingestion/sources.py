# The sources registry: which repositories and Jira projects live in rag_db, and
# which Jira sites they come from.
#
# Two jobs, both here so the scripts agree on the answer:
#
#  1. Read the Jira site settings from the environment. Several sites are
#     configured with JIRA_SITES (a comma-separated list of aliases); each alias
#     then has its own settings, so a token from one site is never sent to
#     another:
#
#       JIRA_SITES=acme,oss
#       JIRA_ACME_BASE_URL=https://acme.atlassian.net
#       JIRA_ACME_EMAIL=you@acme.com
#       JIRA_ACME_API_TOKEN=...
#       JIRA_ACME_PROJECTS=SCRUM,ENG        # what to ingest when nothing is named
#       JIRA_OSS_BASE_URL=https://oss.atlassian.net
#       ...
#
#     A single site can still be set the old way, with JIRA_BASE_URL,
#     JIRA_EMAIL, JIRA_API_TOKEN and JIRA_PROJECTS. Its alias is then "default".
#
#  2. Keep public.sources up to date (sources.sql) so the app, the ingestion and
#     the question-answering step all see the same list.
#
# Nothing here opens a connection: every function takes the cursor it should use,
# so the scripts keep using their own connection and tests need no database.

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
SCHEMA_FILE = HERE / "sources.sql"

GITHUB = "github"
JIRA = "jira"
KINDS = (GITHUB, JIRA)


class SourceConfigError(ValueError):
    """The environment describes a Jira site or source that cannot be used."""


# ---------------------------------------------------------------------
# Jira sites
# ---------------------------------------------------------------------
def site_host(base_url):
    """The site as the database records it: the lower-case host, no scheme or path."""
    host = (urlparse((base_url or "").strip()).netloc or (base_url or "").strip())
    return host.strip().lower().rstrip("/")


@dataclass(frozen=True)
class JiraSite:
    """One Jira Cloud site and the account used to read it."""

    alias: str
    base_url: str
    email: str
    api_token: str
    projects: tuple = ()

    @property
    def host(self):
        return site_host(self.base_url)

    def __repr__(self):
        # Never print the token, even in an error trace.
        return f"JiraSite(alias={self.alias!r}, host={self.host!r}, projects={list(self.projects)!r})"


def _alias_env(alias):
    return "JIRA_" + "".join(c if c.isalnum() else "_" for c in alias).upper()


def _projects(raw):
    return tuple(p.strip() for p in (raw or "").split(",") if p.strip())


def _site(alias, prefix, env):
    """Build a JiraSite from <prefix>_BASE_URL, _EMAIL and _API_TOKEN in env."""
    base_url = (env.get(f"{prefix}_BASE_URL") or "").strip()
    email = (env.get(f"{prefix}_EMAIL") or "").strip()
    token = (env.get(f"{prefix}_API_TOKEN") or "").strip()
    projects = _projects(env.get(f"{prefix}_PROJECTS") or env.get(f"{prefix}_PROJECT"))

    missing = [
        name for name, value in (
            (f"{prefix}_BASE_URL", base_url),
            (f"{prefix}_EMAIL", email),
            (f"{prefix}_API_TOKEN", token),
        ) if not value
    ]
    if missing:
        raise SourceConfigError(f"Jira site {alias!r} is missing {', '.join(missing)}.")
    if not site_host(base_url):
        raise SourceConfigError(f"{prefix}_BASE_URL must be a Jira site URL, not {base_url!r}.")
    return JiraSite(alias=alias, base_url=base_url, email=email, api_token=token, projects=projects)


def jira_sites_from_env(env=None):
    """
    Every configured Jira site, in the order JIRA_SITES lists them.
    Empty list when no Jira site is configured at all.
    """
    env = os.environ if env is None else env
    aliases = _projects(env.get("JIRA_SITES"))
    if aliases:
        return [_site(alias, _alias_env(alias), env) for alias in aliases]

    if not env.get("JIRA_BASE_URL"):
        return []
    return [_site("default", "JIRA", env)]


def find_site(sites, alias_or_host):
    """The site called alias_or_host, by alias or by host, or None."""
    wanted = (alias_or_host or "").strip().lower()
    for site in sites:
        if wanted in (site.alias.lower(), site.host):
            return site
    return None


def resolve_jira_target(raw, sites):
    """
    Turn "acme/SCRUM", "acme" (all of that site's projects) or "SCRUM" (the only
    configured site, or the site that has that project) into (JiraSite, project).

    Raises SourceConfigError when the target is ambiguous or unknown, rather than
    guessing which site's "SCRUM" was meant.
    """
    text = (raw or "").strip()
    if not text:
        raise SourceConfigError("A Jira target cannot be empty.")
    if not sites:
        raise SourceConfigError("No Jira site is configured. Set JIRA_SITES or JIRA_BASE_URL.")

    if "/" in text:
        site_name, _, project = text.partition("/")
        site = find_site(sites, site_name)
        if site is None:
            known = ", ".join(s.alias for s in sites)
            raise SourceConfigError(f"Unknown Jira site {site_name!r}; configured: {known}.")
        return site, project.strip().upper()

    # A bare site alias means every project that site lists.
    site = find_site(sites, text)
    if site is not None:
        return site, ""

    # A bare project key: only safe when exactly one site has it.
    project = text.strip().upper()
    holders = [s for s in sites if project in {p.upper() for p in s.projects}]
    if len(holders) == 1:
        return holders[0], project
    if not holders and len(sites) == 1:
        return sites[0], project
    if len(holders) > 1:
        options = ", ".join(f"{s.alias}/{project}" for s in holders)
        raise SourceConfigError(
            f"{project} exists on several Jira sites; write one of {options}."
        )
    known = ", ".join(s.alias for s in sites)
    raise SourceConfigError(
        f"{project} is not in any site's JIRA_<SITE>_PROJECTS ({known}); "
        f"write <site>/{project} to use it anyway."
    )


def jira_targets(raw_targets, sites):
    """
    Resolve --jira arguments into [(JiraSite, project)]. With no targets, every
    project each site lists in JIRA_<SITE>_PROJECTS.
    """
    if raw_targets:
        seen, targets = set(), []
        for raw in raw_targets:
            site, project = resolve_jira_target(raw, sites)
            if not project:
                # "acme" on its own: every project that site lists.
                if not site.projects:
                    raise SourceConfigError(
                        f"{site.alias} lists no projects; set JIRA_{site.alias.upper()}_PROJECTS "
                        f"or write {site.alias}/<PROJECT>."
                    )
                for listed in site.projects:
                    if (site.host, listed.upper()) not in seen:
                        seen.add((site.host, listed.upper()))
                        targets.append((site, listed.upper()))
                continue
            key = (site.host, project.upper())
            if key not in seen:
                seen.add(key)
                targets.append((site, project.upper()))
        return targets

    targets = []
    for site in sites:
        for project in site.projects:
            targets.append((site, project.upper()))
    if not targets:
        raise SourceConfigError(
            "Nothing to ingest from Jira: name a project with --jira, or set "
            "JIRA_<SITE>_PROJECTS."
        )
    return targets


# ---------------------------------------------------------------------
# Source ids
# ---------------------------------------------------------------------
def github_id(full_name):
    """"owner/name" as the registry stores it; also accepts a GitHub URL."""
    text = (full_name or "").strip()
    if "://" in text or text.lower().startswith("github.com/"):
        url = text if "://" in text else "https://" + text
        parts = [p for p in urlparse(url).path.split("/") if p]
        text = "/".join(parts[:2])
    owner, _, name = text.strip("/").partition("/")
    if not owner or not name:
        raise SourceConfigError(f"Not a repository: {full_name!r} (expected owner/name).")
    return f"{owner}/{name}"


def jira_id(site, project_key):
    """The registry key for one Jira project on one site."""
    host = site.host if isinstance(site, JiraSite) else site_host(site)
    return f"{host}/{(project_key or '').strip().upper()}"


# ---------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------
# Used when PG_DSN isn't set: the Docker Postgres from USAGE.md, password via PGPASSWORD.
# The same defaults as ingest.py, so the API and the ingestion read one database.
DB = dict(host="localhost", port=5433, dbname="rag_db", user="postgres")


def connect(schema="public"):
    """The rag_db connection the registry lives in, for callers that have no connection yet."""
    import psycopg2  # imported here: the parsing helpers above need no database driver

    options = f"-c search_path={schema}"
    dsn = os.environ.get("PG_DSN")
    return psycopg2.connect(dsn, options=options) if dsn else psycopg2.connect(options=options, **DB)


def ensure_schema(conn):
    """
    Create public.sources if the database has not seen sources.sql yet. Safe to call
    before every run: the file only adds what is missing. Returns True when it ran.
    """
    with conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.sources')")
        if cur.fetchone()[0] is not None:
            return False
        # The app asks for several things at once on its first load. Without the lock, each
        # request would create the table, and all but one would fail on the duplicate.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('sources.sql'))")
        cur.execute("SELECT to_regclass('public.sources')")
        if cur.fetchone()[0] is not None:
            return False
        cur.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
    return True


def upsert_source(cur, kind, external_id, *, label=None, site=None, project_key=None,
                  selected=None):
    """
    Record one source and return its id. An existing row keeps its selection and
    sync state unless `selected` says otherwise, so re-running ingestion never
    silently re-selects a source the user turned off.
    """
    if kind not in KINDS:
        raise SourceConfigError(f"kind must be one of {', '.join(KINDS)}, not {kind!r}.")
    cur.execute(
        """
        INSERT INTO sources (kind, external_id, label, site, project_key, selected)
        VALUES (%s, %s, %s, %s, %s, COALESCE(%s, TRUE))
        ON CONFLICT (kind, external_id) DO UPDATE SET
            label       = COALESCE(EXCLUDED.label, sources.label),
            site        = COALESCE(EXCLUDED.site, sources.site),
            project_key = COALESCE(EXCLUDED.project_key, sources.project_key),
            selected    = COALESCE(%s, sources.selected)
        RETURNING id
        """,
        (kind, external_id, label, site, project_key, selected, selected),
    )
    return cur.fetchone()[0]


def record_sync(cur, source_id, error=None):
    """Stamp a finished (or failed) ingestion. The time only moves on success."""
    cur.execute(
        """
        UPDATE sources
        SET last_synced_at = CASE WHEN %s IS NULL THEN now() ELSE last_synced_at END,
            last_error     = %s
        WHERE id = %s
        """,
        (error, error, source_id),
    )


def set_selected(cur, kind, external_ids, selected):
    """Select or deselect sources by id; returns how many rows changed."""
    ids = list(external_ids)
    if not ids:
        return 0
    cur.execute(
        "UPDATE sources SET selected = %s WHERE kind = %s AND external_id = ANY(%s)",
        (selected, kind, ids),
    )
    return cur.rowcount


def list_sources(cur, kind=None, selected=None):
    """The registry as dicts, oldest first."""
    clauses, params = [], []
    if kind:
        clauses.append("kind = %s")
        params.append(kind)
    if selected is not None:
        clauses.append("selected = %s")
        params.append(selected)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    cur.execute(
        "SELECT id, kind, external_id, label, site, project_key, selected, "
        "last_synced_at, last_error FROM sources" + where + " ORDER BY kind, external_id",
        params,
    )
    columns = ("id", "kind", "external_id", "label", "site", "project_key", "selected",
               "last_synced_at", "last_error")
    return [dict(zip(columns, row)) for row in cur.fetchall()]
