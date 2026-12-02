// Projects: a workspace one person owns, holding repositories and Jira boards.
// Backend contract: app/projects_api.py (transport) and app/projects_store.py (SQL).
// Replace this file wholesale if the API changes; nothing else in the app reads projects.

const API_URL = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

export interface ProjectRepository {
  id: number;
  full_name: string;
}

export interface ProjectBoard {
  site: string;
  board_jira_id: number;
  /** The board's name once it has been ingested; null while it has not. */
  name: string | null;
  project_key: string | null;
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
  repositories: ProjectRepository[];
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
    throw new ProjectsError("The backend is not reachable.");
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

export function deleteProject(id: number): Promise<void> {
  return call<void>(`/projects/${id}`, { method: "DELETE" });
}

export function addRepository(projectId: number, fullName: string): Promise<Project> {
  return call<Project>(`/projects/${projectId}/repositories`, {
    method: "POST",
    body: JSON.stringify({ full_name: fullName }),
  });
}

export function removeRepository(projectId: number, repositoryId: number): Promise<Project> {
  return call<Project>(`/projects/${projectId}/repositories/${repositoryId}`, { method: "DELETE" });
}

export function addBoard(projectId: number, site: string, boardJiraId: number): Promise<Project> {
  return call<Project>(`/projects/${projectId}/boards`, {
    method: "POST",
    body: JSON.stringify({ site, board_jira_id: boardJiraId }),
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
