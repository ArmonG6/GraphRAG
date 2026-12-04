import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  ProjectsError,
  addBoard,
  addRepository,
  availableSources,
  createProject,
  deleteProject,
  enrichRepository,
  listProjects,
  removeBoard,
  removeRepository,
  slugFrom,
  yearsAgo,
  type AvailableSources,
  type Project,
} from "./api/projects";
import type { Session } from "./api/session";
import { parseSiteInput } from "./api/sources";

/**
 * The Projects screen: create a workspace, and put repositories and Jira boards in it.
 *
 * Deliberately self-contained: it knows only ./api/projects, so the SQL, the endpoints and
 * this component can each be replaced without touching the others. It reuses the classes the
 * add-source dialog already uses, so it adds no CSS of its own.
 */
export default function ProjectsPanel({
  session, selectedId, onClose,
}: { session: Session; selectedId: number | null; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [available, setAvailable] = useState<AvailableSources | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugEdited, setSlugEdited] = useState(false);
  // The project created while the panel is open: it starts open, ready for its repositories.
  const [createdId, setCreatedId] = useState<number | null>(null);
  const [repoUrl, setRepoUrl] = useState("");
  // On by default: without summaries and embeddings, "what changed about X" finds nothing.
  const [repoEnrich, setRepoEnrich] = useState(true);
  // Three years is enough history to answer from, and keeps a huge repository tractable.
  const [repoSince, setRepoSince] = useState(yearsAgo(3));
  // A board can be added before it is ingested: its id is the number in the board's URL.
  const [boardSite, setBoardSite] = useState("");
  const [boardId, setBoardId] = useState("");
  // Optional, and what makes the project's questions cover Jira before the board is ingested.
  const [boardKey, setBoardKey] = useState("");
  // While any repository is still being ingested, the panel asks again so the state settles.
  const ingesting =
    projects?.some(
      (project) =>
        project.repositories.some((repo) => pending(repo) || running(repo)) ||
        project.boards.some((board) => board.project_key !== null && pending(board)),
    ) ?? false;
  // The project shown open: the one just created, else the one picked in the header, else the
  // first (with All sources picked, or a selection that is no longer in the list).
  const openId =
    createdId ??
    (projects?.some((project) => project.id === selectedId) ? selectedId : projects?.[0]?.id);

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

  useEffect(() => {
    if (!ingesting) return;
    const timer = setInterval(() => void refresh(), 4000);
    return () => clearInterval(timer);
  }, [ingesting, refresh]);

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
      const created = await createProject({
        name: trimmed,
        slug: slug.trim() || slugFrom(trimmed),
        owner_email: session.email,
      });
      setCreatedId(created.id);
      setName("");
      setSlug("");
      setSlugEdited(false);
    });
  }

  /** The ingested repositories not already in this project. */
  function freeRepositories(project: Project) {
    const taken = new Set(project.repositories.map((repo) => repo.full_name));
    return (available?.repositories ?? []).filter((repo) => !taken.has(repo.full_name));
  }

  type Linked = {
    ingested: boolean;
    last_error: string | null;
    last_synced_at: string | null;
    commits?: number;
    summarized?: number;
    job?: { status: string; started_at: string; step?: string | null; line: string | null } | null;
  };

  /** True while that item's ingestion is running, first time or a re-run. */
  function running(item: Linked): boolean {
    return item.job?.status === "running" || item.job?.status === "queued";
  }

  /** "2:13", the time the running job has taken. */
  function elapsed(item: Linked): string {
    if (!item.job) return "";
    const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(item.job.started_at)) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }

  /** What the running job is doing: fetching, enriching, or projecting into the graph. */
  function phase(item: Linked): string {
    const step = item.job?.step ?? "";
    if (/enrich\.py|summarize_prs|embed_summaries/.test(step)) return "summarising…";
    if (/sync_github_graph|sync_jira_graph|expertise/.test(step)) return "building the graph…";
    // Older runs summarise inside run.py: fall back to what it is printing ([12/414] …, "analyzed").
    const line = item.job?.line ?? "";
    if (/^\[\d+\/\d+\]/.test(line.trim()) || /analy[sz]ed/i.test(line)) return "summarising…";
    return "ingesting…";
  }

  /** "ingested", "summarising… (0:42) · 25 commits", "FAILED" or "not ingested". */
  function stateOf(item: Linked): string {
    if (running(item)) {
      const line = item.job?.line?.replace(/^\$ .*/, "");
      return [phase(item), elapsed(item), line].filter(Boolean).join(" · ");
    }
    if (item.last_error) return "FAILED";
    if (item.ingested) return "ingested";
    // No job and nothing ingested: a job that ended with the process, or one that never ran.
    return "not ingested — add it again";
  }

  function stateTitle(item: Linked): string {
    if (item.last_error) return item.last_error;
    return item.last_synced_at ? `synced ${item.last_synced_at}` : "not finished yet";
  }

  /** Poll while anything is running, or has neither finished nor failed. */
  function pending(item: Linked): boolean {
    return running(item) || (!item.ingested && !item.last_error);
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
          A project is a workspace you own: it holds repositories and Jira boards, and a
          conversation is answered from what its project holds. Adding a repository or a board
          starts ingesting it; each row shows ingested, ingesting…, FAILED or MISSING.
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
                <details open={project.id === openId}>
                  <summary className="projects-head">
                    <strong>{project.name}</strong>{" "}
                    <span className="field-hint">
                      {project.slug} · {project.repositories.length} repo
                      {project.repositories.length === 1 ? "" : "s"} · {project.boards.length} board
                      {project.boards.length === 1 ? "" : "s"}
                      {project.id === selectedId ? " · selected" : ""}
                    </span>
                  </summary>
                <div className="projects-head">
                  <span className="field-hint">{project.owner_login ?? project.owner_email}</span>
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
                    <span key={repo.full_name} className="chip" title={stateTitle(repo)}>
                      {repo.full_name} · {stateOf(repo)}
                      {repo.ingested && repo.commits
                        ? ` · ${repo.summarized ?? 0}/${repo.commits} summarised`
                        : ""}
                      {repo.ingested &&
                        repo.commits !== undefined &&
                        (repo.summarized ?? 0) < repo.commits &&
                        !running(repo) && (
                          <button
                            type="button"
                            title="Write the summaries and vectors this repository is missing"
                            onClick={() => void run(() => enrichRepository(project.id, repo.full_name))}
                          >
                            summarise
                          </button>
                        )}
                      <button
                        type="button"
                        onClick={() => void run(() => removeRepository(project.id, repo.full_name))}
                        aria-label={`Remove ${repo.full_name}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                  <form
                    onSubmit={(event) => {
                      event.preventDefault();
                      const url = repoUrl.trim();
                      if (!url) return;
                      setRepoUrl("");
                      void run(() => addRepository(project.id, url, repoEnrich, repoSince));
                    }}
                  >
                    <input
                      value={repoUrl}
                      onChange={(event) => setRepoUrl(event.target.value)}
                      placeholder="https://github.com/owner/name"
                      aria-label={`Add a repository to ${project.name} by link`}
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <label className="field-hint">
                      since{" "}
                      <input
                        type="date"
                        value={repoSince}
                        onChange={(event) => setRepoSince(event.target.value)}
                        aria-label={`Only history since a date, for a new repository in ${project.name}`}
                      />{" "}
                      (blank = all history)
                    </label>
                    <label className="field-hint">
                      <input
                        type="checkbox"
                        checked={repoEnrich}
                        onChange={(event) => setRepoEnrich(event.target.checked)}
                        aria-label="Summarise commits and pull requests with an LLM"
                      />{" "}
                      summarise (needed for topic questions; costs a little, slower)
                    </label>
                    <button type="submit" className="button-secondary" disabled={busy || !repoUrl.trim()}>
                      Add and ingest
                    </button>
                  </form>
                </div>

                <div className="projects-contents">
                  <span className="field-hint">Jira boards:</span>{" "}
                  {project.boards.length === 0 && <span className="field-hint">none</span>}
                  {project.boards.map((board) => (
                    <span key={`${board.site}|${board.board_jira_id}`} className="chip" title={stateTitle(board)}>
                      {board.name ?? `${board.site} board ${board.board_jira_id}`}
                      {board.project_key ? ` · ${board.project_key}` : " · MISSING project key"}
                      {" · "}
                      {board.project_key ? stateOf(board) : "MISSING"}
                      <button
                        type="button"
                        onClick={() => void run(() => removeBoard(project.id, board.site, board.board_jira_id))}
                        aria-label={`Remove board ${board.board_jira_id}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                  <form
                    onSubmit={(event) => {
                      event.preventDefault();
                      const site = parseSiteInput(boardSite);
                      if ("error" in site) {
                        setError(site.error);
                        return;
                      }
                      const id = Number(boardId.trim());
                      if (!Number.isInteger(id) || id < 1) {
                        setError("A board id is the number in the board's URL, like …/boards/1.");
                        return;
                      }
                      setError(null);
                      const key = boardKey.trim().toUpperCase();
                      setBoardSite("");
                      setBoardId("");
                      setBoardKey("");
                      void run(() => addBoard(project.id, site.site, id, key || undefined));
                    }}
                  >
                    <input
                      value={boardSite}
                      onChange={(event) => setBoardSite(event.target.value)}
                      placeholder="acme.atlassian.net"
                      aria-label={`Jira site for a new board in ${project.name}`}
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <input
                      value={boardId}
                      onChange={(event) => setBoardId(event.target.value)}
                      placeholder="board id"
                      inputMode="numeric"
                      aria-label={`Board id for a new board in ${project.name}`}
                      autoComplete="off"
                    />
                    <input
                      value={boardKey}
                      onChange={(event) => setBoardKey(event.target.value)}
                      placeholder="project key (SCRUM)"
                      aria-label={`Jira project key for a new board in ${project.name}`}
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <button
                      type="submit"
                      className="button-secondary"
                      disabled={busy || !boardSite.trim() || !boardId.trim() || !boardKey.trim()}
                    >
                      Add board
                    </button>
                    <span className="field-hint">
                      The board id is the number in the board URL (…/boards/1); the key is the Jira
                      project (SCRUM). The key is checked before anything is stored, and adding the
                      board ingests that project.
                    </span>
                  </form>
                  {freeBoards(project).length > 0 && (
                    <select
                      aria-label={`Add a Jira board to ${project.name}`}
                      defaultValue=""
                      disabled={busy}
                      onChange={(e) => {
                        const board = freeBoards(project).find(
                          (b) => `${b.site}|${b.board_jira_id}` === e.target.value,
                        );
                        // The backend needs the board's Jira project to ingest it, and an
                        // ingested board already knows it: send it, as the form above does.
                        const key = board?.project_key;
                        if (board && key) {
                          void run(() => addBoard(project.id, board.site, board.board_jira_id, key));
                        }
                      }}
                    >
                      <option value="">Add an ingested board…</option>
                      {freeBoards(project).map((board) => (
                        <option
                          key={`${board.site}|${board.board_jira_id}`}
                          value={`${board.site}|${board.board_jira_id}`}
                          // A board with no single Jira project can only be added by id above,
                          // with the key typed in.
                          disabled={!board.project_key}
                        >
                          {board.name} · {board.site} ·{" "}
                          {board.project_key ?? "no Jira project: add it by id above"}
                        </option>
                      ))}
                    </select>
                  )}
                </div>
                </details>
              </li>
            ))}
          </ul>
        )}
      </div>
    </dialog>
  );
}
