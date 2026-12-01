import { useEffect, useMemo, useRef, useState } from "react";
import { describeSelection, has, isEmpty, type Selection, type SourceKind } from "./api/sources";
import Icon from "./Icon";

/** One row of the picker: a repository, or one Jira project on one site. */
export interface PickSource {
  kind: SourceKind;
  /** "owner/name" for a repository, "<site>/<KEY>" for a Jira project: what the selection holds. */
  externalId: string;
  /** The name without its owner or site, e.g. "todocheck" or "SCRUM". */
  title: string;
  /** The owner or the site, e.g. "presmihaylov" or "acme.atlassian.net". */
  subtitle: string;
  /** A repository's ingestion state, when one is running or stopped. */
  status?: "ready" | "ingesting" | "failed";
  /** A demo repository from api/repos.ts: clicking an unready one opens its simulated card. */
  demo?: boolean;
  percent?: number;
  stage?: string;
  /** What the row says under the name: counts, last sync, or why ingestion stopped. */
  meta?: string;
}

interface Props {
  sources: PickSource[];
  /** The registry has not answered yet: say so rather than showing an empty list. */
  loading?: boolean;
  selection: Selection;
  /** Add or remove one source. The picker stays open: questions can be about several at once. */
  onToggle: (kind: SourceKind, externalId: string) => void;
  /** Back to "all sources". */
  onClear: () => void;
  onAdd: () => void;
  /** Opens the ingestion card of a repository that is ingesting or failed. */
  onShowProgress: (fullName: string) => void;
}

export function RepoName({ fullName }: { fullName: string }) {
  const [owner, name] = fullName.includes("/") ? fullName.split("/", 2) : ["", fullName];
  return (
    <>
      {owner && <span className="repo-owner">{owner}/</span>}
      <span className="repo-name">{name}</span>
    </>
  );
}

/** The header's picker: which repositories and Jira projects questions are about. */
export default function RepoPicker({
  sources, loading = false, selection, onToggle, onClear, onAdd, onShowProgress,
}: Props) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return sources;
    return sources.filter(
      (s) =>
        s.externalId.toLowerCase().includes(q) ||
        s.title.toLowerCase().includes(q) ||
        (s.meta ?? "").toLowerCase().includes(q),
    );
  }, [sources, query]);

  // Closes on a click outside, or on Escape (which returns focus to the button).
  useEffect(() => {
    if (!open) return;
    function onPointerDown(e: PointerEvent) {
      if (!(e.target instanceof Node && rootRef.current?.contains(e.target))) setOpen(false);
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      setOpen(false);
      buttonRef.current?.focus();
    }
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  function toggleOpen() {
    setOpen((o) => !o);
    setQuery("");
  }

  const repositories = shown.filter((s) => s.kind === "github");
  const projects = shown.filter((s) => s.kind === "jira");
  const readyCount = sources.filter((s) => s.kind === "github" && (s.status ?? "ready") === "ready").length;
  const busy = sources.some((s) => s.status === "ingesting");
  const everything = isEmpty(selection);

  function row(source: PickSource) {
    const isSelected = has(selection, source.kind, source.externalId);
    const status = source.status ?? "ready";
    return (
      <button
        key={`${source.kind}:${source.externalId}`}
        className={`repo-option ${status}`}
        aria-pressed={isSelected}
        title={status === "ready" ? source.meta : "Show the ingestion"}
        onClick={() => {
          if (source.demo && status !== "ready") {
            setOpen(false);
            onShowProgress(source.externalId); // the simulated ingestion card
            return;
          }
          onToggle(source.kind, source.externalId); // several sources at once: do not close
        }}
      >
        <Icon name={status === "failed" ? "alert" : source.kind === "jira" ? "ticket" : "repo"} />
        <span className="repo-option-text">
          <span className="repo-option-name">
            {source.kind === "github" ? <RepoName fullName={source.externalId} /> : <span className="repo-name">{source.title}</span>}
          </span>
          <span className="repo-option-meta">
            {source.kind === "jira"
              ? [source.subtitle, "Jira", source.meta].filter(Boolean).join(" · ")
              : source.meta}
          </span>
          {source.status === "ingesting" && source.percent !== undefined && (
            <span className="progress thin" aria-hidden>
              <span style={{ width: `${source.percent ?? 0}%` }} />
            </span>
          )}
        </span>
        {isSelected && <Icon name="check" />}
      </button>
    );
  }

  return (
    <div className="repo-picker" ref={rootRef}>
      <button
        ref={buttonRef}
        className="repo-button"
        onClick={toggleOpen}
        aria-haspopup="dialog"
        aria-expanded={open}
        title="Choose the repositories and Jira projects to ask about"
      >
        <Icon name={everything ? "layers" : "repo"} />
        <span className="repo-button-label">
          <span className="repo-name">{loading ? "Loading sources…" : describeSelection(selection)}</span>
        </span>
        {busy && <span className="repo-busy" title="A repository is being ingested" />}
        <Icon name="chevron" />
      </button>

      {open && (
        <div className="repo-popover" role="dialog" aria-label="Choose the sources to ask about">
          <label className="repo-search">
            <Icon name="search" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search repositories and Jira projects"
              aria-label="Search repositories and Jira projects"
              autoFocus
            />
          </label>

          <div className="repo-options">
            {!query.trim() && (
              <button className="repo-option" aria-current={everything} onClick={onClear}>
                <Icon name="layers" />
                <span className="repo-option-text">
                  <span className="repo-option-name">
                    <span className="repo-name">All sources</span>
                  </span>
                  <span className="repo-option-meta">
                    Ask across all {readyCount} ready repositories and every Jira project
                  </span>
                </span>
                {everything && <Icon name="check" />}
              </button>
            )}

            {loading && <p className="repo-empty">Loading the sources from the backend…</p>}
            {repositories.length > 0 && <p className="repo-group">Repositories</p>}
            {repositories.map(row)}
            {projects.length > 0 && <p className="repo-group">Jira projects</p>}
            {projects.map(row)}

            {!loading && shown.length === 0 && (
              <p className="repo-empty">
                {sources.length === 0
                  ? "No sources yet. Add a repository or a Jira project to start."
                  : `Nothing matches “${query.trim()}”.`}
              </p>
            )}
          </div>

          <div className="repo-footer">
            <button
              className="repo-add"
              onClick={() => {
                setOpen(false);
                onAdd();
              }}
            >
              <Icon name="plus" />
              Add a repository or Jira project
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
