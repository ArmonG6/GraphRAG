import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  ProjectsError,
  addBoard,
  addRepository,
  availableSources,
  createProject,
  deleteProject,
  listProjects,
  removeBoard,
  removeRepository,
  slugFrom,
  type AvailableSources,
  type Project,
} from "./api/projects";
import type { Session } from "./api/session";

/**
 * The Projects screen: create a workspace, and put repositories and Jira boards in it.
 *
 * Deliberately self-contained: it knows only ./api/projects, so the SQL, the endpoints and
 * this component can each be replaced without touching the others. It reuses the classes the
 * add-source dialog already uses, so it adds no CSS of its own.
 */
export default function ProjectsPanel({ session, onClose }: { session: Session; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [available, setAvailable] = useState<AvailableSources | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugEdited, setSlugEdited] = useState(false);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);

  const refresh = useCallback(async () => {
    try {
      const [mine, sources] = await Promise.all([listProjects(), availableSources()]);
      setProjects(mine);
      setAvailable(sources);
    } catch (err) {
      setError(err instanceof ProjectsError ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await action();
      await refresh();
    } catch (err) {
      setError(err instanceof ProjectsError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) return;
    void run(async () => {
      await createProject({
        name: trimmed,
        slug: slug.trim() || slugFrom(trimmed),
        owner_email: session.email,
      });
      setName("");
      setSlug("");
      setSlugEdited(false);
    });
  }

  /** The repositories not already in this project. */
  function freeRepositories(project: Project) {
    const taken = new Set(project.repositories.map((r) => r.id));
    return (available?.repositories ?? []).filter((r) => !taken.has(r.id));
  }

  /** The boards not already in this project ("site|id" is how a board is identified). */
  function freeBoards(project: Project) {
    const taken = new Set(project.boards.map((b) => `${b.site}|${b.board_jira_id}`));
    return (available?.boards ?? []).filter((b) => !taken.has(`${b.site}|${b.board_jira_id}`));
  }

  return (
    <dialog
      ref={dialogRef}
      className="add-repo projects"
      aria-labelledby="projects-title"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClick={(e) => {
        if (e.target === dialogRef.current) onClose();
      }}
    >
      <div>
        <h2 id="projects-title">Projects</h2>
        <p className="add-repo-intro">
          A project is a workspace you own: it holds repositories and Jira boards. It is only a
          view of what has been ingested — nothing here starts an ingestion.
        </p>

        <form onSubmit={submit} noValidate>
          <label htmlFor="project-name">New project</label>
          <input
            id="project-name"
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              if (!slugEdited) setSlug(slugFrom(e.target.value));
            }}
            placeholder="Contribution Intelligence"
            autoComplete="off"
            autoFocus
          />
          <label htmlFor="project-slug">Slug</label>
          <input
            id="project-slug"
            value={slug}
            onChange={(e) => {
              setSlug(e.target.value);
              setSlugEdited(true);
            }}
            placeholder="contribution-intelligence"
            autoComplete="off"
            spellCheck={false}
          />
          <div className="dialog-actions">
            <button type="button" className="button-secondary" onClick={onClose}>
              Close
            </button>
            <button type="submit" className="button-primary" disabled={busy || !name.trim()}>
              Create project
            </button>
          </div>
        </form>

        {error && (
          <p className="field-error" role="alert">
            {error}
          </p>
        )}

        {projects === null ? (
          <p className="field-hint">Loading projects…</p>
        ) : projects.length === 0 ? (
          <p className="field-hint">No projects yet. Create one above.</p>
        ) : (
          <ul className="projects-list">
            {projects.map((project) => (
              <li key={project.id} className="projects-item">
                <div className="projects-head">
                  <strong>{project.name}</strong>{" "}
                  <span className="field-hint">
                    {project.slug} · {project.owner_login ?? project.owner_email}
                  </span>
                  <button
                    type="button"
                    className="button-secondary"
                    disabled={busy}
                    onClick={() => void run(() => deleteProject(project.id))}
                    title="Delete this project; its repositories and boards are not deleted"
                  >
                    Delete
                  </button>
                </div>

                <div className="projects-contents">
                  <span className="field-hint">Repositories:</span>{" "}
                  {project.repositories.length === 0 && <span className="field-hint">none</span>}
                  {project.repositories.map((repo) => (
                    <span key={repo.id} className="chip">
                      {repo.full_name}
                      <button
                        type="button"
                        onClick={() => void run(() => removeRepository(project.id, repo.id))}
                        aria-label={`Remove ${repo.full_name}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                  {freeRepositories(project).length > 0 && (
                    <select
                      aria-label={`Add a repository to ${project.name}`}
                      defaultValue=""
                      disabled={busy}
                      onChange={(e) => {
                        const value = e.target.value;
                        if (value) void run(() => addRepository(project.id, value));
                      }}
                    >
                      <option value="">Add repository…</option>
                      {freeRepositories(project).map((repo) => (
                        <option key={repo.id} value={repo.full_name}>
                          {repo.full_name}
                        </option>
                      ))}
                    </select>
                  )}
                </div>

                <div className="projects-contents">
                  <span className="field-hint">Jira boards:</span>{" "}
                  {project.boards.length === 0 && <span className="field-hint">none</span>}
                  {project.boards.map((board) => (
                    <span key={`${board.site}|${board.board_jira_id}`} className="chip">
                      {board.name ?? `${board.site} board ${board.board_jira_id} (not ingested)`}
                      <button
                        type="button"
                        onClick={() => void run(() => removeBoard(project.id, board.site, board.board_jira_id))}
                        aria-label={`Remove board ${board.board_jira_id}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                  {freeBoards(project).length > 0 && (
                    <select
                      aria-label={`Add a Jira board to ${project.name}`}
                      defaultValue=""
                      disabled={busy}
                      onChange={(e) => {
                        const [site, id] = e.target.value.split("|");
                        if (site && id) void run(() => addBoard(project.id, site, Number(id)));
                      }}
                    >
                      <option value="">Add Jira board…</option>
                      {freeBoards(project).map((board) => (
                        <option key={`${board.site}|${board.board_jira_id}`} value={`${board.site}|${board.board_jira_id}`}>
                          {board.name} · {board.site}
                        </option>
                      ))}
                    </select>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </dialog>
  );
}
