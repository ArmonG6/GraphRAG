import { useEffect, useMemo, useRef, useState } from "react";
import { STAGES, formatCount, ingestionPercent, timeAgo, type Repo } from "./api/repos";
import Icon from "./Icon";

interface Props {
  repos: Repo[];
  /** "owner/name", or null for all repositories. */
  selected: string | null;
  onSelect: (repo: string | null) => void;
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

/** The header's repository picker: which repository questions are about. */
export default function RepoPicker({ repos, selected, onSelect, onAdd, onShowProgress }: Props) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return repos;
    return repos.filter((r) => r.fullName.toLowerCase().includes(q) || r.description.toLowerCase().includes(q));
  }, [repos, query]);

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

  function toggle() {
    setOpen((o) => !o);
    setQuery("");
  }

  function choose(repo: string | null) {
    onSelect(repo);
    setOpen(false);
    buttonRef.current?.focus();
  }

  const readyCount = repos.filter((r) => r.status === "ready").length;
  const busy = repos.some((r) => r.status === "ingesting");

  return (
    <div className="repo-picker" ref={rootRef}>
      <button
        ref={buttonRef}
        className="repo-button"
        onClick={toggle}
        aria-haspopup="dialog"
        aria-expanded={open}
        title="Choose the repository to ask about"
      >
        <Icon name={selected ? "repo" : "layers"} />
        <span className="repo-button-label">
          {selected ? <RepoName fullName={selected} /> : <span className="repo-name">All repositories</span>}
        </span>
        {busy && <span className="repo-busy" title="A repository is being ingested" />}
        <Icon name="chevron" />
      </button>

      {open && (
        <div className="repo-popover" role="dialog" aria-label="Choose a repository">
          <label className="repo-search">
            <Icon name="search" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search repositories"
              aria-label="Search repositories"
              autoFocus
            />
          </label>

          <div className="repo-options">
            {!query.trim() && (
              <button className="repo-option" aria-current={selected === null} onClick={() => choose(null)}>
                <Icon name="layers" />
                <span className="repo-option-text">
                  <span className="repo-option-name">
                    <span className="repo-name">All repositories</span>
                  </span>
                  <span className="repo-option-meta">Ask across all {readyCount} ready repositories</span>
                </span>
                {selected === null && <Icon name="check" />}
              </button>
            )}

            {shown.map((repo) => {
              const isSelected = repo.fullName === selected;
              const stage = repo.ingestion ? STAGES[repo.ingestion.stage]?.label : undefined;
              return (
                <button
                  key={repo.fullName}
                  className={`repo-option ${repo.status}`}
                  aria-current={isSelected}
                  title={repo.status === "ready" ? repo.description : "Show the ingestion"}
                  onClick={() => {
                    if (repo.status === "ready") {
                      choose(repo.fullName);
                    } else {
                      setOpen(false);
                      onShowProgress(repo.fullName);
                    }
                  }}
                >
                  <Icon name={repo.status === "failed" ? "alert" : "repo"} />
                  <span className="repo-option-text">
                    <span className="repo-option-name">
                      <RepoName fullName={repo.fullName} />
                    </span>
                    {repo.status === "ingesting" ? (
                      <>
                        <span className="repo-option-meta">
                          Ingesting · {stage} · {ingestionPercent(repo)}%
                        </span>
                        <span className="progress thin" aria-hidden>
                          <span style={{ width: `${ingestionPercent(repo)}%` }} />
                        </span>
                      </>
                    ) : repo.status === "failed" ? (
                      <span className="repo-option-meta">Stopped at “{stage}” · show details</span>
                    ) : (
                      <span className="repo-option-meta">
                        {[
                          repo.language,
                          formatCount(repo.commits, "commit"),
                          formatCount(repo.pullRequests, "PR"),
                          repo.lastSyncedAt ? `synced ${timeAgo(repo.lastSyncedAt)}` : null,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    )}
                  </span>
                  {isSelected && <Icon name="check" />}
                </button>
              );
            })}

            {shown.length === 0 && <p className="repo-empty">No repositories match “{query.trim()}”.</p>}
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
              Add repository
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
