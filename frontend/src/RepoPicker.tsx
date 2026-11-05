import { useEffect, useMemo, useRef, useState } from "react";
import { formatCount, timeAgo, type Repo } from "./api/repos";
import Icon from "./Icon";

interface Props {
  repos: Repo[];
  /** "owner/name", or null for all repositories. */
  selected: string | null;
  onSelect: (repo: string | null) => void;
}

function RepoName({ fullName }: { fullName: string }) {
  const [owner, name] = fullName.includes("/") ? fullName.split("/", 2) : ["", fullName];
  return (
    <>
      {owner && <span className="repo-owner">{owner}/</span>}
      <span className="repo-name">{name}</span>
    </>
  );
}

/** The header's repository picker: which repository questions are about. */
export default function RepoPicker({ repos, selected, onSelect }: Props) {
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
                  <span className="repo-option-meta">Ask across all {repos.length} repositories</span>
                </span>
                {selected === null && <Icon name="check" />}
              </button>
            )}

            {shown.map((repo) => {
              const isSelected = repo.fullName === selected;
              return (
                <button
                  key={repo.fullName}
                  className="repo-option"
                  aria-current={isSelected}
                  title={repo.description}
                  onClick={() => choose(repo.fullName)}
                >
                  <Icon name="repo" />
                  <span className="repo-option-text">
                    <span className="repo-option-name">
                      <RepoName fullName={repo.fullName} />
                    </span>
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
                  </span>
                  {isSelected && <Icon name="check" />}
                </button>
              );
            })}

            {shown.length === 0 && <p className="repo-empty">No repositories match “{query.trim()}”.</p>}
          </div>

          <div className="repo-footer">
            <button className="repo-add" disabled title="Coming next: add a repository and watch it being ingested">
              <Icon name="plus" />
              Add repository
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
