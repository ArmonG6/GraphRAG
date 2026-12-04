// Projects: a workspace one person owns, holding repositories and Jira boards.
// Backend contract: app/projects_api.py (transport) and app/projects_store.py (SQL).
// Replace this file wholesale if the API changes; nothing else in the app reads projects.

const API_URL = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

/** The part of an ingestion job a project row needs. */
export interface IngestJob {
  status: "queued" | "running" | "succeeded" | "failed";
  started_at: string;
  /** The command being run, e.g. "… ingestion/enrich.py" — which phase you are in. */
  step?: string | null;
  /** The last line it printed, e.g. "  ...25 commits" — a sign of life while it works. */
  line: string | null;
}

export interface ProjectRepository {
  /** "owner/name". The link is the name, so it exists before the repository is ingested. */
  full_name: string;
  /** True once the repository row exists in the database. */
  ingested: boolean;
  /** When the last ingestion finished, if one has. */
  last_synced_at: string | null;
  /** Why the last ingestion failed, if it did. */
  last_error: string | null;
  /** Commits ingested for this repository, and how many already have a summary. */
  commits?: number;
  summarized?: number;
  /** The ingestion running right now, if any: its status, start, and last printed line. */
  job?: IngestJob | null;
}

export interface ProjectBoard {
  site: string;
  board_jira_id: number;
  /** The board's name once it has been ingested; null while it has not. */
  name: string | null;
  /** The Jira project it belongs to ("SCRUM"), from the board or given when it was added. */
  project_key: string | null;
  /** True once that Jira project's ingestion finished. */
  ingested: boolean;
  last_synced_at: string | null;
  /** Why the last ingestion failed, if it did. */
  last_error: string | null;
  /** Commits ingested for this repository, and how many already have a summary. */
  commits?: number;
  summarized?: number;
  /** The ingestion running right now, if any: its status, start, and last printed line. */
  job?: IngestJob | null;
}

export interface Project {
  id: number;
  slug: string;
  name: string;
  description: string | null;
  owner_email: string;
  /** Their GitHub account id, when one is known. */
  owner_id: number | null;
  owner_login: string | null;
  created_at: string;
  updated_at: string;
  repositories: ProjectRepository[];
  boards: ProjectBoard[];
}

export interface AvailableSources {
  repositories: { id: number; full_name: string }[];
  boards: { site: string; board_jira_id: number; name: string; project_key: string | null }[];
}

export class ProjectsError extends Error {}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch {
    // A CORS refusal looks like a network failure to the browser, so name the URL and the
    // likely cause instead of the unhelpful "not reachable".
    throw new ProjectsError(
      `Could not reach the API at ${API_URL}. Is it running, and does it allow this page's ` +
        `origin (CORS_ORIGINS)?`,
    );
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => null)) as { detail?: string } | null;
    throw new ProjectsError(body?.detail ?? `Request failed (${res.status}).`);
  }
  return (res.status === 204 ? undefined : await res.json()) as T;
}

/** Every project, or only one person's. */
export function listProjects(owner?: string): Promise<Project[]> {
  const query = owner ? `?owner=${encodeURIComponent(owner)}` : "";
  return call<Project[]>(`/projects${query}`);
}

export function createProject(input: {
  slug: string;
  name: string;
  owner_email: string;
  description?: string;
}): Promise<Project> {
  return call<Project>("/projects", { method: "POST", body: JSON.stringify(input) });
}

/** Change what a project is called. Its slug, the id it was created with, stays the same. */
export function renameProject(id: number, name: string): Promise<Project> {
  return call<Project>(`/projects/${id}`, { method: "PATCH", body: JSON.stringify({ name }) });
}

export function deleteProject(id: number): Promise<void> {
  return call<void>(`/projects/${id}`, { method: "DELETE" });
}

/**
 * Add a repository by link. The backend normalises it and starts ingesting if needed.
 * `enrich` also writes an LLM summary per commit/PR and embeds them (topic search needs
 * that); it costs one model call per item, so a quick look can turn it off.
 */
export function addRepository(
  projectId: number,
  url: string,
  enrich = true,
  since?: string,
): Promise<Project> {
  const query = new URLSearchParams({ enrich: String(enrich) });
  if (since) query.set("since", since);
  return call<Project>(`/projects/${projectId}/repositories?${query}`, {
    method: "POST",
    body: JSON.stringify({ url }),
  });
}

/** Write the summaries and vectors this repository is missing; no re-ingest. */
export function enrichRepository(projectId: number, fullName: string): Promise<Project> {
  return call<Project>(
    `/projects/${projectId}/repositories/enrich?full_name=${encodeURIComponent(fullName)}`,
    { method: "POST" },
  );
}

/** A date this many years back, as YYYY-MM-DD: a sane default history for a big repository. */
export function yearsAgo(years: number, now = new Date()): string {
  const then = new Date(now);
  then.setFullYear(then.getFullYear() - years);
  return then.toISOString().slice(0, 10);
}

export function removeRepository(projectId: number, fullName: string): Promise<Project> {
  return call<Project>(
    `/projects/${projectId}/repositories?full_name=${encodeURIComponent(fullName)}`,
    { method: "DELETE" },
  );
}

export function addBoard(
  projectId: number,
  site: string,
  boardJiraId: number,
  jiraProjectKey?: string,
): Promise<Project> {
  return call<Project>(`/projects/${projectId}/boards`, {
    method: "POST",
    body: JSON.stringify({ site, board_jira_id: boardJiraId, jira_project_key: jiraProjectKey }),
  });
}

export function removeBoard(projectId: number, site: string, boardJiraId: number): Promise<Project> {
  return call<Project>(
    `/projects/${projectId}/boards/${encodeURIComponent(site)}/${boardJiraId}`,
    { method: "DELETE" },
  );
}

/** What a project can be filled with: ingested repositories, and ingested Jira boards. */
export function availableSources(): Promise<AvailableSources> {
  return call<AvailableSources>("/projects/available-sources");
}

/** "My Project!" -> "my-project": a slug from a name, for the form's default. */
export function slugFrom(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40);
}
