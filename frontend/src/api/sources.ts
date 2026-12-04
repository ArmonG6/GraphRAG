// The sources the app can answer from, and the selection sent with every question.
//
// The list is public.sources in Postgres: every repository and Jira project that has been
// ingested, whether it is selected, and when it last synced. The backend serves it at
// GET /sources (backend/app/api.py):
//
//   { available: true,  sources: [{ id, kind: "github" | "jira", external_id, label, ... }] }
//   { available: false, sources: [], error: "... Start Postgres and check PG_DSN ..." }
//
// When the registry cannot be read, the app keeps working: `available` is false, the caller
// falls back to the demo repositories in api/repos.ts, and selection stays in this browser.

const API_URL = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

const SELECTION_KEY = "contribution-intelligence.selection.v1";

export type SourceKind = "github" | "jira";

/** One row of the registry. */
export interface Source {
  id: number;
  kind: SourceKind;
  /** "owner/name" for a repository, "<site>/<KEY>" for a Jira project. */
  external_id: string;
  label: string | null;
  /** Jira only: the site host, e.g. "acme.atlassian.net". */
  site: string | null;
  /** Jira only: "SCRUM". */
  project_key: string | null;
  /** Selected sources are the ones questions are answered from. */
  selected: boolean;
  last_synced_at: string | null;
  /** Why the last ingestion failed, when it did. */
  last_error: string | null;
}

export interface SourcesResponse {
  available: boolean;
  sources: Source[];
  error: string | null;
}

/** What a question is allowed to use. Empty means everything. */
export interface Selection {
  repos: string[];
  jiraProjects: string[];
}

export const EMPTY_SELECTION: Selection = { repos: [], jiraProjects: [] };

/** The registry, or null when the backend has none (no Postgres, or the API is down). */
export async function fetchSources(signal?: AbortSignal): Promise<SourcesResponse | null> {
  try {
    const res = await fetch(`${API_URL}/sources`, { signal });
    if (!res.ok) return null;
    return (await res.json()) as SourcesResponse;
  } catch {
    return null; // offline, or the API is not running: the demo data still works
  }
}

/** Select or deselect a source in the registry. Returns the updated row. */
export async function setSourceSelected(id: number, selected: boolean): Promise<Source | null> {
  try {
    const res = await fetch(`${API_URL}/sources/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ selected }),
    });
    if (!res.ok) return null;
    return (await res.json()) as Source;
  } catch {
    return null;
  }
}

/**
 * Register a repository or a Jira project. Ingesting it is a separate step
 * (`python run.py --repo ...` or `--project ...`); the row appears straight away.
 */
export async function addSource(input: {
  kind: "github";
  external_id: string;
} | {
  kind: "jira";
  site: string;
  project_key: string;
}): Promise<{ source: Source } | { error: string }> {
  try {
    const res = await fetch(`${API_URL}/sources`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    if (!res.ok) {
      const detail = (await res.json().catch(() => null)) as { detail?: string } | null;
      return { error: detail?.detail ?? `The source could not be added (${res.status}).` };
    }
    return { source: (await res.json()) as Source };
  } catch {
    return { error: "The backend is not reachable." };
  }
}

// --- Ingestion -------------------------------------------------------------------------

/** One ingestion run started from the app (backend/app/ingest_jobs.py). */
export interface IngestJob {
  source_id: number;
  kind: SourceKind;
  /** "owner/name" or "<site>/<KEY>". */
  target: string;
  status: "queued" | "running" | "succeeded" | "failed";
  started_at: string;
  finished_at: string | null;
  /** Why it failed, in one line. */
  error: string | null;
  /** The last lines the ingestion printed. */
  log: string[];
}

/** Start filling the database for a source. `enrich` also summarizes every commit (LLM, slow). */
export async function startIngest(
  id: number,
  enrich = false,
): Promise<{ job: IngestJob } | { error: string }> {
  try {
    const res = await fetch(`${API_URL}/sources/${id}/ingest?enrich=${enrich}`, { method: "POST" });
    if (!res.ok) {
      const detail = (await res.json().catch(() => null)) as { detail?: string } | null;
      return { error: detail?.detail ?? `The ingestion could not start (${res.status}).` };
    }
    return { job: (await res.json()) as IngestJob };
  } catch {
    return { error: "The backend is not reachable." };
  }
}

/** Every ingestion this backend process is running or has finished. Null when it cannot be read. */
export async function fetchJobs(signal?: AbortSignal): Promise<IngestJob[] | null> {
  try {
    const res = await fetch(`${API_URL}/ingest`, { signal });
    if (!res.ok) return null;
    const body = (await res.json()) as { available: boolean; jobs: IngestJob[] };
    return body.available ? body.jobs : null;
  } catch {
    return null;
  }
}

/** The job for one source, if there is one. */
export function jobFor(jobs: IngestJob[], sourceId: number): IngestJob | undefined {
  return jobs.find((job) => job.source_id === sourceId);
}

// --- Selection -------------------------------------------------------------------------

export function isEmpty(selection: Selection): boolean {
  return selection.repos.length === 0 && selection.jiraProjects.length === 0;
}

export function has(selection: Selection, kind: SourceKind, externalId: string): boolean {
  return (kind === "github" ? selection.repos : selection.jiraProjects).includes(externalId);
}

/** Add or remove one source, keeping the rest. */
export function toggle(selection: Selection, kind: SourceKind, externalId: string): Selection {
  const key = kind === "github" ? "repos" : "jiraProjects";
  const current = selection[key];
  const next = current.includes(externalId)
    ? current.filter((id) => id !== externalId)
    : [...current, externalId];
  return { ...selection, [key]: next };
}

/** The selection as the backend takes it (backend/app/api.py Selection). */
export function toChatSelection(selection: Selection): { repos: string[]; jira_projects: string[] } {
  return { repos: selection.repos, jira_projects: selection.jiraProjects };
}

/** The same sources, in the same order: two selections are equal when this matches. */
export function selectionKey(selection: Selection): string {
  return JSON.stringify([[...selection.repos].sort(), [...selection.jiraProjects].sort()]);
}

/** What the header and the empty screen call the selection. */
export function describeSelection(selection: Selection): string {
  const count = selection.repos.length + selection.jiraProjects.length;
  if (count === 0) return "All sources";
  if (count === 1) return selection.repos[0] ?? selection.jiraProjects[0];
  return `${count} sources`;
}

/** The sources in the selection, for a summary line like "acme/shop, SCRUM (acme)". */
export function selectionNames(selection: Selection, sources: Source[]): string[] {
  return sources
    .filter((s) => has(selection, s.kind, s.external_id))
    .map((s) => (s.kind === "jira" ? `${s.project_key ?? s.external_id} (${s.site ?? ""})` : s.external_id));
}

export function loadSelection(fallback: Selection = EMPTY_SELECTION): Selection {
  try {
    const raw = localStorage.getItem(SELECTION_KEY);
    if (raw) {
      const saved = JSON.parse(raw) as Partial<Selection>;
      if (Array.isArray(saved.repos) || Array.isArray(saved.jiraProjects)) {
        return { repos: saved.repos ?? [], jiraProjects: saved.jiraProjects ?? [] };
      }
    }
  } catch {
    // Storage blocked or unreadable: start from the fallback.
  }
  return fallback;
}

export function saveSelection(selection: Selection): void {
  try {
    localStorage.setItem(SELECTION_KEY, JSON.stringify(selection));
  } catch {
    // Storage blocked: the choice lasts until the page is reloaded.
  }
}

/** "owner/name" from "owner/name" or a GitHub link, or why the text isn't one. */
export function parseRepoInput(text: string): { fullName: string } | { error: string } {
  const value = text.trim();
  if (!value) return { error: "Enter a repository." };
  const match =
    value.match(/^(?:https?:\/\/)?(?:www\.)?github\.com\/([\w.-]+)\/([\w.-]+?)(?:\.git)?(?:[/?#].*)?$/i) ??
    value.match(/^([\w.-]+)\/([\w.-]+?)(?:\.git)?$/);
  if (!match) return { error: "Use owner/name or a GitHub link, like presmihaylov/todocheck." };
  return { fullName: `${match[1]}/${match[2]}` };
}

/**
 * A Jira site host from what someone types ("acme.atlassian.net", "https://acme.atlassian.net/"),
 * or why the text isn't one. The backend stores the host without the scheme.
 */
export function parseSiteInput(text: string): { site: string } | { error: string } {
  const value = text.trim().replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
  if (!value) return { error: "Enter the Jira site, like acme.atlassian.net." };
  if (!/^[a-z0-9.-]+\.[a-z]{2,}$/i.test(value)) {
    return { error: "Use the site only, like acme.atlassian.net (no path)." };
  }
  return { site: value.toLowerCase() };
}

/** A project key as Jira writes it ("SCRUM"), or why the text isn't one. */
export function parseProjectInput(text: string): { projectKey: string } | { error: string } {
  const value = text.trim().toUpperCase();
  if (!value) return { error: "Enter the project key, like SCRUM." };
  if (!/^[A-Z][A-Z0-9_]*$/.test(value)) return { error: "A project key is letters and digits, like SCRUM." };
  return { projectKey: value };
}
