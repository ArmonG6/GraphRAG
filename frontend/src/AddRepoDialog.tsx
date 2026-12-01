import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  addSource,
  parseProjectInput,
  parseRepoInput,
  parseSiteInput,
  type Source,
} from "./api/sources";

interface Props {
  /** Repositories already added ("owner/name"), which can't be added twice. */
  existing: string[];
  /** True when the backend has a sources registry, so what is added goes into it. */
  registry: boolean;
  /** Demo mode: the app keeps its own list, and simulates the ingestion. */
  onAdd: (fullName: string) => void;
  /** The source the backend registered (has a registry only). */
  onAdded: (source: Source) => void;
  onClose: () => void;
}

type Kind = "github" | "jira";

/** "Add a repository or a Jira project": a modal dialog (Escape or a click outside closes it). */
export default function AddRepoDialog({ existing, registry, onAdd, onAdded, onClose }: Props) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [kind, setKind] = useState<Kind>("github");
  const [value, setValue] = useState("");
  const [site, setSite] = useState("");
  const [project, setProject] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);

  function switchKind(next: Kind) {
    setKind(next);
    setError(null);
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (busy) return;

    if (kind === "github") {
      const parsed = parseRepoInput(value);
      if ("error" in parsed) {
        setError(parsed.error);
        return;
      }
      const known = existing.find((name) => name.toLowerCase() === parsed.fullName.toLowerCase());
      if (known) {
        setError(`${known} is already added.`);
        return;
      }
      if (!registry) {
        onAdd(parsed.fullName);
        return;
      }
      setBusy(true);
      const result = await addSource({ kind: "github", external_id: parsed.fullName });
      setBusy(false);
      if ("error" in result) {
        setError(result.error);
        return;
      }
      onAdded(result.source);
      return;
    }

    const parsedSite = parseSiteInput(site);
    if ("error" in parsedSite) {
      setError(parsedSite.error);
      return;
    }
    const parsedProject = parseProjectInput(project);
    if ("error" in parsedProject) {
      setError(parsedProject.error);
      return;
    }
    if (!registry) {
      setError("Jira projects need the backend: start it with Postgres, and run setup_db.py in backend/ingestion.");
      return;
    }
    setBusy(true);
    const result = await addSource({
      kind: "jira",
      site: parsedSite.site,
      project_key: parsedProject.projectKey,
    });
    setBusy(false);
    if ("error" in result) {
      setError(result.error);
      return;
    }
    onAdded(result.source);
  }

  return (
    <dialog
      ref={dialogRef}
      className="add-repo"
      aria-labelledby="add-repo-title"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      // The dialog itself only receives clicks on its backdrop: the form fills it.
      onClick={(e) => {
        if (e.target === dialogRef.current) onClose();
      }}
    >
      <form onSubmit={submit} noValidate>
        <h2 id="add-repo-title">Add a source</h2>
        <p className="add-repo-intro">
          A repository is fetched from GitHub, every commit summarized, and the graph and expertise scores built. A
          Jira project is read from Jira Cloud, with its issues, comments and changelog.
        </p>

        <div className="add-repo-kinds" role="tablist" aria-label="What to add">
          <button
            type="button"
            role="tab"
            aria-selected={kind === "github"}
            className={kind === "github" ? "chip on" : "chip"}
            onClick={() => switchKind("github")}
          >
            GitHub repository
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={kind === "jira"}
            className={kind === "jira" ? "chip on" : "chip"}
            onClick={() => switchKind("jira")}
          >
            Jira project
          </button>
        </div>

        {kind === "github" ? (
          <>
            <label htmlFor="add-repo-input">GitHub repository</label>
            <input
              id="add-repo-input"
              value={value}
              onChange={(e) => {
                setValue(e.target.value);
                setError(null);
              }}
              placeholder="owner/name or https://github.com/owner/name"
              aria-invalid={error !== null}
              aria-describedby={error ? "add-repo-error" : "add-repo-hint"}
              autoComplete="off"
              spellCheck={false}
              autoFocus
            />
            <p id="add-repo-hint" className="field-hint">
              For example presmihaylov/todocheck
            </p>
          </>
        ) : (
          <>
            <label htmlFor="add-jira-site">Jira site</label>
            <input
              id="add-jira-site"
              value={site}
              onChange={(e) => {
                setSite(e.target.value);
                setError(null);
              }}
              placeholder="acme.atlassian.net"
              aria-describedby="add-jira-hint"
              autoComplete="off"
              spellCheck={false}
              autoFocus
            />
            <label htmlFor="add-jira-project">Project key</label>
            <input
              id="add-jira-project"
              value={project}
              onChange={(e) => {
                setProject(e.target.value);
                setError(null);
              }}
              placeholder="SCRUM"
              aria-describedby={error ? "add-repo-error" : "add-jira-hint"}
              autoComplete="off"
              spellCheck={false}
            />
            <p id="add-jira-hint" className="field-hint">
              The project key is the issue prefix, as in SCRUM-52. Reading it needs the site&apos;s credentials in
              backend/.env (JIRA_SITES, or JIRA_BASE_URL).
            </p>
          </>
        )}

        {error && (
          <p id="add-repo-error" className="field-error" role="alert">
            {error}
          </p>
        )}

        <div className="dialog-actions">
          <button type="button" className="button-secondary" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="button-primary" disabled={busy}>
            {busy ? "Adding…" : kind === "github" ? "Add repository" : "Add project"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
