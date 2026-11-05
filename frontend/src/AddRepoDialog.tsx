import { useEffect, useRef, useState, type FormEvent } from "react";
import { parseRepoInput } from "./api/repos";

interface Props {
  /** Repositories already added ("owner/name"), which can't be added twice. */
  existing: string[];
  onAdd: (fullName: string) => void;
  onClose: () => void;
}

/** "Add a repository": a modal dialog (Escape or a click outside closes it). */
export default function AddRepoDialog({ existing, onAdd, onClose }: Props) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);

  function submit(e: FormEvent) {
    e.preventDefault();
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
    onAdd(parsed.fullName);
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
        <h2 id="add-repo-title">Add a repository</h2>
        <p className="add-repo-intro">
          The app fetches its history from GitHub, summarizes each commit, and builds the graph and expertise scores.
          Large repositories take a while; you can keep chatting in the meantime.
        </p>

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
        {error ? (
          <p id="add-repo-error" className="field-error" role="alert">
            {error}
          </p>
        ) : (
          <p id="add-repo-hint" className="field-hint">
            For example presmihaylov/todocheck
          </p>
        )}

        <div className="dialog-actions">
          <button type="button" className="button-secondary" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="button-primary">
            Add and ingest
          </button>
        </div>
      </form>
    </dialog>
  );
}
