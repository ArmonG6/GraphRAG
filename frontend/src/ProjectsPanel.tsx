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
  renameProject,
  slugFrom,
  yearsAgo,
  type AvailableSources,
  type IngestJob,
  type Project,
} from "./api/projects";
import type { Session } from "./api/session";
import { parseSiteInput } from "./api/sources";
import Icon from "./Icon";

/** A repository or board in a project: what its row needs to say how its ingestion went. */
type Linked = {
  ingested: boolean;
  last_error: string | null;
  last_synced_at: string | null;
  commits?: number;
  summarized?: number;
  job?: IngestJob | null;
};

/** What a row's status pill says. `detail` is shown under the row: the reason or the last log line. */
type Status = { tone: "ok" | "busy" | "failed" | "idle"; label: string; detail?: string };

/** True while that item's ingestion is running, first time or a re-run. */
function running(item: Linked): boolean {
  return item.job?.status === "running" || item.job?.status === "queued";
}

/** Poll while anything is running, or has neither finished nor failed. */
function pending(item: Linked): boolean {
  return running(item) || (!item.ingested && !item.last_error);
}

/** "2:13", the time the running job has taken. */
function elapsed(item: Linked): string {
  if (!item.job) return "";
  const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(item.job.started_at)) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

/** Which part of the ingestion is running, from the step's command. */
function phase(item: Linked): string {
  const step = item.job?.step ?? "";
  if (/enrich\.py|summarize_prs|embed_summaries/.test(step)) return "Summarising";
  if (/sync_github_graph|sync_jira_graph|expertise/.test(step)) return "Building the graph";
  // Older runs summarise inside run.py: fall back to what it is printing ([12/414] …, "analyzed").
  const line = item.job?.line ?? "";
  if (/^\[\d+\/\d+\]/.test(line.trim()) || /analy[sz]ed/i.test(line)) return "Summarising";
  return "Ingesting";
}

function statusOf(item: Linked): Status {
  if (running(item)) {
    const line = item.job?.line?.replace(/^\$ .*/, "").trim();
    return { tone: "busy", label: `${phase(item)} · ${elapsed(item)}`, detail: line || undefined };
  }
  if (item.last_error) return { tone: "failed", label: "Failed", detail: item.last_error };
  if (item.ingested) return { tone: "ok", label: "Ingested" };
  // No job and nothing ingested: a job that ended with the process, or one that never ran.
  return { tone: "idle", label: "Not ingested", detail: "The run did not finish. Remove it and add it again." };
}

function StatusPill({ status, title }: { status: Status; title?: string }) {
  return (
    <span className={`status-pill ${status.tone}`} title={title}>
      {status.tone === "busy" ? (
        <span className="repo-busy" aria-hidden />
      ) : status.tone === "failed" ? (
        <Icon name="alert" />
      ) : (
        <span className="status-dot" aria-hidden />
      )}
      {status.label}
    </span>
  );
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/**
 * The Projects screen: create a workspace, and put repositories and Jira boards in it.
 *
 * Your projects are listed on the left; the one chosen there is shown on the right, with its
 * repositories and boards and the forms that add more. It opens on the project picked in the
 * header. Deliberately self-contained: it knows only ./api/projects, so the SQL, the endpoints
 * and this component can each be replaced without touching the others.
 */
export default function ProjectsPanel({
  session, selectedId, onClose,
}: { session: Session; selectedId: number | null; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [available, setAvailable] = useState<AvailableSources | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // What the right-hand side shows: a project by id, the new-project form, or (null) the
  // project picked in the header, falling back to the first.
  const [viewing, setViewing] = useState<number | "new" | null>(null);
  // The delete or remove waiting for a second click: "project", "repo:owner/name" or "board:site|id".
  const [confirming, setConfirming] = useState<string | null>(null);
  // The project's new name while it is being typed; null when it isn't being renamed.
  const [renaming, setRenaming] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugEdited, setSlugEdited] = useState(false);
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

  const creating = viewing === "new" || projects?.length === 0;
  const shown = creating
    ? null
    : (projects?.find((project) => project.id === viewing) ??
      projects?.find((project) => project.id === selectedId) ??
      projects?.[0] ??
      null);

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
    setConfirming(null);
    try {
      await action();
      await refresh();
    } catch (err) {
      setError(err instanceof ProjectsError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function show(next: number | "new") {
    setViewing(next);
    setConfirming(null);
    setRenaming(null);
    setError(null);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) return;
    void run(async () => {
      const created = await createProject({
        name: trimmed,
        slug: slug.trim() || slugFrom(trimmed),
        owner_email: session.email ?? session.username ?? session.name,
      });
      // Open the new project, ready for its repositories.
      setViewing(created.id);
      setName("");
      setSlug("");
      setSlugEdited(false);
    });
  }

  /** The boards not already in this project ("site|id" is how a board is identified). */
  function freeBoards(project: Project) {
    const taken = new Set(project.boards.map((b) => `${b.site}|${b.board_jira_id}`));
    return (available?.boards ?? []).filter((b) => !taken.has(`${b.site}|${b.board_jira_id}`));
  }

  /** Remove's two clicks: × asks, then Cancel or Remove. */
  function removeActions(key: string, label: string, remove: () => Promise<unknown>) {
    return confirming === key ? (
      <>
        <span className="projects-row-ask">Remove from this project?</span>
        <button type="button" className="text-button muted" onClick={() => setConfirming(null)}>
          Cancel
        </button>
        <button type="button" className="text-button" disabled={busy} onClick={() => void run(remove)}>
          Remove
        </button>
      </>
    ) : (
      <button
        type="button"
        className="icon-button small"
        onClick={() => setConfirming(key)}
        aria-label={`Remove ${label}`}
        title="Remove from this project (its ingested data is kept)"
      >
        <Icon name="close" />
      </button>
    );
  }

  function newProjectForm() {
    const first = projects?.length === 0;
    return (
      <form className="projects-form" onSubmit={submit} noValidate>
        <h3>{first ? "Create your first project" : "New project"}</h3>
        <p className="field-hint">Name it, then add its repositories and Jira boards.</p>
        <label htmlFor="project-name">Name</label>
        <input
          id="project-name"
          className="projects-input"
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
          className="projects-input"
          value={slug}
          onChange={(e) => {
            setSlug(e.target.value);
            setSlugEdited(true);
          }}
          placeholder="contribution-intelligence"
          autoComplete="off"
          spellCheck={false}
        />
        <p className="field-hint">A short id for the project, made from its name.</p>
        <div className="dialog-actions">
          {!first && (
            <button type="button" className="button-secondary" onClick={() => show(projects?.[0]?.id ?? "new")}>
              Cancel
            </button>
          )}
          <button type="submit" className="button-primary" disabled={busy || !name.trim()}>
            Create project
          </button>
        </div>
      </form>
    );
  }

  function rename(project: Project, event: FormEvent) {
    event.preventDefault();
    const trimmed = renaming?.trim();
    if (!trimmed) return;
    if (trimmed === project.name) return setRenaming(null);
    void run(async () => {
      await renameProject(project.id, trimmed);
      setRenaming(null);
    });
  }

  function projectDetail(project: Project) {
    const boards = freeBoards(project);
    return (
      <>
        <div className="projects-detail-head">
          <div className="projects-detail-title">
            {renaming === null ? (
              <div className="projects-name">
                <h3>{project.name}</h3>
                <button
                  type="button"
                  className="icon-button small"
                  onClick={() => setRenaming(project.name)}
                  aria-label={`Rename ${project.name}`}
                  title="Rename this project"
                >
                  <Icon name="pencil" />
                </button>
              </div>
            ) : (
              <form className="projects-rename-form" onSubmit={(event) => rename(project, event)}>
                <input
                  className="projects-input"
                  value={renaming}
                  onChange={(e) => setRenaming(e.target.value)}
                  onFocus={(e) => e.target.select()}
                  aria-label="Project name"
                  autoComplete="off"
                  autoFocus
                />
                <button type="submit" className="text-button" disabled={busy || !renaming.trim()}>
                  Save
                </button>
                <button type="button" className="text-button muted" onClick={() => setRenaming(null)}>
                  Cancel
                </button>
              </form>
            )}
            <p className="field-hint">
              {project.slug} · {project.owner_login ?? project.owner_email}
            </p>
          </div>
          {confirming !== "project" && renaming === null && (
            <button
              type="button"
              className="button-secondary projects-delete"
              disabled={busy}
              onClick={() => setConfirming("project")}
            >
              <Icon name="trash" />
              Delete project
            </button>
          )}
        </div>
        {confirming === "project" && (
          <div className="projects-confirm" role="group" aria-label={`Delete ${project.name}`}>
            <span>
              Delete <strong>{project.name}</strong>? Its repositories and boards stay ingested.
            </span>
            <button type="button" className="button-secondary" onClick={() => setConfirming(null)}>
              Cancel
            </button>
            <button
              type="button"
              className="button-primary"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  await deleteProject(project.id);
                  setViewing(null);
                })
              }
            >
              Delete
            </button>
          </div>
        )}

        <section className="projects-section" aria-labelledby="projects-repos">
          <h4 id="projects-repos" className="projects-section-title">
            Repositories <span className="projects-count">{project.repositories.length}</span>
          </h4>
          {project.repositories.length === 0 ? (
            <p className="projects-empty">No repositories yet. Add one below.</p>
          ) : (
            <ul className="projects-rows">
              {project.repositories.map((repo) => {
                const status = statusOf(repo);
                const missing = (repo.commits ?? 0) - (repo.summarized ?? 0);
                return (
                  <li key={repo.full_name} className="projects-row">
                    <Icon name="repo" />
                    <div className="projects-row-main">
                      <span className="projects-row-name">{repo.full_name}</span>
                      <span className="projects-row-meta">
                        <StatusPill
                          status={status}
                          title={repo.last_synced_at ? `Last synced ${repo.last_synced_at}` : undefined}
                        />
                        {repo.ingested && repo.commits ? (
                          <span>
                            {repo.summarized ?? 0}/{plural(repo.commits, "commit", "commits")} summarised
                          </span>
                        ) : null}
                      </span>
                      {status.detail && (
                        <span className={`projects-row-detail ${status.tone}`}>{status.detail}</span>
                      )}
                    </div>
                    <div className="projects-row-actions">
                      {repo.ingested && missing > 0 && !running(repo) && confirming !== `repo:${repo.full_name}` && (
                        <button
                          type="button"
                          className="text-button"
                          disabled={busy}
                          title="Write the summaries and vectors this repository is missing"
                          onClick={() => void run(() => enrichRepository(project.id, repo.full_name))}
                        >
                          Summarise {missing} missing
                        </button>
                      )}
                      {removeActions(`repo:${repo.full_name}`, repo.full_name, () =>
                        removeRepository(project.id, repo.full_name),
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
          <form
            className="projects-add"
            onSubmit={(event) => {
              event.preventDefault();
              const url = repoUrl.trim();
              if (!url) return;
              setRepoUrl("");
              void run(() => addRepository(project.id, url, repoEnrich, repoSince));
            }}
          >
            <div className="projects-add-row">
              <input
                className="projects-input"
                value={repoUrl}
                onChange={(event) => setRepoUrl(event.target.value)}
                placeholder="owner/name or a GitHub link"
                aria-label={`Add a repository to ${project.name} by link`}
                autoComplete="off"
                spellCheck={false}
              />
              <label className="projects-since">
                Since
                <input
                  type="date"
                  className="projects-input"
                  value={repoSince}
                  onChange={(event) => setRepoSince(event.target.value)}
                  aria-label={`Only history since a date, for a new repository in ${project.name}`}
                />
              </label>
              <button type="submit" className="button-secondary" disabled={busy || !repoUrl.trim()}>
                Add and ingest
              </button>
            </div>
            <label className="projects-check">
              <input
                type="checkbox"
                checked={repoEnrich}
                onChange={(event) => setRepoEnrich(event.target.checked)}
                aria-label="Summarise commits and pull requests with an LLM"
              />
              Write summaries
              <span className="field-hint">needed for topic questions; costs a little and takes longer</span>
            </label>
            <p className="field-hint">Clear the date to ingest all history.</p>
          </form>
        </section>

        <section className="projects-section" aria-labelledby="projects-boards">
          <h4 id="projects-boards" className="projects-section-title">
            Jira boards <span className="projects-count">{project.boards.length}</span>
          </h4>
          {project.boards.length === 0 ? (
            <p className="projects-empty">No Jira boards yet. Add one below.</p>
          ) : (
            <ul className="projects-rows">
              {project.boards.map((board) => {
                const key = `board:${board.site}|${board.board_jira_id}`;
                const status: Status = board.project_key
                  ? statusOf(board)
                  : { tone: "failed", label: "Missing project key", detail: "Remove it and add it again with its key." };
                return (
                  <li key={key} className="projects-row">
                    <Icon name="ticket" />
                    <div className="projects-row-main">
                      <span className="projects-row-name">
                        {board.name ?? `${board.site} board ${board.board_jira_id}`}
                      </span>
                      <span className="projects-row-meta">
                        <StatusPill status={status} />
                        {board.project_key && <span>{board.project_key}</span>}
                        {board.name && <span>{board.site}</span>}
                      </span>
                      {status.detail && (
                        <span className={`projects-row-detail ${status.tone}`}>{status.detail}</span>
                      )}
                    </div>
                    <div className="projects-row-actions">
                      {removeActions(key, `board ${board.board_jira_id}`, () =>
                        removeBoard(project.id, board.site, board.board_jira_id),
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
          <form
            className="projects-add"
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
            <div className="projects-add-row">
              <input
                className="projects-input"
                value={boardSite}
                onChange={(event) => setBoardSite(event.target.value)}
                placeholder="acme.atlassian.net"
                aria-label={`Jira site for a new board in ${project.name}`}
                autoComplete="off"
                spellCheck={false}
              />
              <input
                className="projects-input narrow"
                value={boardId}
                onChange={(event) => setBoardId(event.target.value)}
                placeholder="Board id"
                inputMode="numeric"
                aria-label={`Board id for a new board in ${project.name}`}
                autoComplete="off"
              />
              <input
                className="projects-input narrow"
                value={boardKey}
                onChange={(event) => setBoardKey(event.target.value)}
                placeholder="Key (SCRUM)"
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
            </div>
            <p className="field-hint">
              The board id is the number in the board's URL (…/boards/1), and the key is its Jira
              project. The key is checked before anything is stored, and adding the board ingests
              that project.
            </p>
          </form>
          {boards.length > 0 && (
            <select
              className="projects-input projects-select"
              aria-label={`Add a Jira board to ${project.name}`}
              value=""
              disabled={busy}
              onChange={(e) => {
                const board = boards.find((b) => `${b.site}|${b.board_jira_id}` === e.target.value);
                // The backend needs the board's Jira project to ingest it, and an
                // ingested board already knows it: send it, as the form above does.
                const key = board?.project_key;
                if (board && key) {
                  void run(() => addBoard(project.id, board.site, board.board_jira_id, key));
                }
              }}
            >
              <option value="">Or add a board that is already ingested…</option>
              {boards.map((board) => (
                <option
                  key={`${board.site}|${board.board_jira_id}`}
                  value={`${board.site}|${board.board_jira_id}`}
                  // A board with no single Jira project can only be added by id above,
                  // with the key typed in.
                  disabled={!board.project_key}
                >
                  {board.name} · {board.site} · {board.project_key ?? "no Jira project: add it by id above"}
                </option>
              ))}
            </select>
          )}
        </section>
      </>
    );
  }

  return (
    <dialog
      ref={dialogRef}
      className="projects-dialog"
      aria-labelledby="projects-title"
      onCancel={(e) => {
        e.preventDefault();
        // Escape while renaming only gives up the new name.
        if (renaming !== null) setRenaming(null);
        else onClose();
      }}
      onClick={(e) => {
        if (e.target === dialogRef.current) onClose();
      }}
    >
      <header className="projects-top">
        <div>
          <h2 id="projects-title">Projects</h2>
          <p>
            A project groups repositories and Jira boards. A chat answers from the project picked
            at the top of the page.
          </p>
        </div>
        <button type="button" className="icon-button" onClick={onClose} aria-label="Close" title="Close">
          <Icon name="close" />
        </button>
      </header>

      {error && (
        <p className="projects-error" role="alert">
          <Icon name="alert" />
          {error}
        </p>
      )}

      <div className="projects-body">
        <nav className="projects-nav" aria-label="Your projects">
          <button
            type="button"
            className="projects-new"
            aria-current={creating}
            aria-label="New project"
            onClick={() => show("new")}
          >
            <Icon name="plus" />
            <span>
              New<span className="projects-new-more"> project</span>
            </span>
          </button>
          {/* On a phone the list below is hidden and this dropdown takes its place. */}
          {projects && projects.length > 0 && (
            <select
              className="projects-input projects-switch"
              aria-label="Project"
              value={creating ? "new" : String(shown?.id ?? "")}
              onChange={(e) => show(e.target.value === "new" ? "new" : Number(e.target.value))}
            >
              {projects.map((project) => (
                <option key={project.id} value={project.id}>
                  {project.name}
                  {project.id === selectedId ? " (in use)" : ""}
                </option>
              ))}
              {creating && <option value="new">New project</option>}
            </select>
          )}
          {projects === null && <p className="projects-nav-note">Loading projects…</p>}
          {projects?.map((project) => {
            const working = [...project.repositories, ...project.boards].filter(running).length;
            return (
              <button
                key={project.id}
                type="button"
                className="repo-option"
                aria-current={!creating && shown?.id === project.id}
                onClick={() => show(project.id)}
              >
                <Icon name="projects" />
                <span className="repo-option-text">
                  <span className="repo-option-name">{project.name}</span>
                  <span className="repo-option-meta">
                    {plural(project.repositories.length, "repo", "repos")} ·{" "}
                    {plural(project.boards.length, "board", "boards")}
                  </span>
                </span>
                {working > 0 && (
                  <span className="repo-busy" role="img" aria-label={`Ingesting ${working}`} title={`Ingesting ${working}`} />
                )}
                {project.id === selectedId && (
                  <span className="projects-tag" title="The project this chat answers from">
                    In use
                  </span>
                )}
              </button>
            );
          })}
        </nav>

        <section className="projects-detail">
          {projects === null ? null : creating ? newProjectForm() : shown && projectDetail(shown)}
        </section>
      </div>
    </dialog>
  );
}
