import { useEffect, useRef, useState } from "react";
import type { Project } from "./api/projects";
import Icon from "./Icon";

interface Props {
  projects: Project[] | null;
  /** The project the conversation is about; null means every source. */
  selected: number | null;
  onSelect: (projectId: number | null) => void;
  onManage: () => void;
}

/**
 * The header's project picker: a conversation is about one project, which is the set of
 * repositories and Jira boards it holds. "All sources" answers without a project.
 */
export default function ProjectPicker({ projects, selected, onSelect, onManage }: Props) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const current = projects?.find((project) => project.id === selected) ?? null;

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

  function choose(projectId: number | null) {
    onSelect(projectId);
    setOpen(false);
    buttonRef.current?.focus();
  }

  const label =
    projects === null ? "Loading projects…" : current ? current.name : "All sources";

  return (
    <div className="repo-picker" ref={rootRef}>
      <button
        ref={buttonRef}
        className="repo-button"
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="dialog"
        aria-expanded={open}
        title="Choose the project this conversation is about"
      >
        <Icon name={current ? "projects" : "layers"} />
        <span className="repo-button-label">
          <span className="repo-name">{label}</span>
        </span>
        <Icon name="chevron" />
      </button>

      {open && (
        <div className="repo-popover" role="dialog" aria-label="Choose a project">
          <div className="repo-options">
            <button className="repo-option" aria-current={selected === null} onClick={() => choose(null)}>
              <Icon name="layers" />
              <span className="repo-option-text">
                <span className="repo-option-name">
                  <span className="repo-name">All sources</span>
                </span>
                <span className="repo-option-meta">Answer across everything ingested</span>
              </span>
              {selected === null && <Icon name="check" />}
            </button>

            {projects?.map((project) => {
              const repos = project.repositories.length;
              const boards = project.boards.length;
              const ingesting = project.repositories.filter((repo) => !repo.ingested).length;
              return (
                <button
                  key={project.id}
                  className="repo-option"
                  aria-current={project.id === selected}
                  onClick={() => choose(project.id)}
                >
                  <Icon name="projects" />
                  <span className="repo-option-text">
                    <span className="repo-option-name">
                      <span className="repo-name">{project.name}</span>
                    </span>
                    <span className="repo-option-meta">
                      {[
                        `${repos} repositor${repos === 1 ? "y" : "ies"}`,
                        `${boards} board${boards === 1 ? "" : "s"}`,
                        ingesting ? `ingesting ${ingesting}…` : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </span>
                  </span>
                  {project.id === selected && <Icon name="check" />}
                </button>
              );
            })}

            {projects?.length === 0 && (
              <p className="repo-empty">No projects yet. Create one to group repositories and boards.</p>
            )}
          </div>

          <div className="repo-footer">
            <button
              className="repo-add"
              onClick={() => {
                setOpen(false);
                onManage();
              }}
            >
              <Icon name="plus" />
              Manage projects
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
