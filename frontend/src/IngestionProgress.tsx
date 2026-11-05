import { STAGES, elapsed, formatCount, ingestionPercent, stageTotal, type Repo } from "./api/repos";
import Icon from "./Icon";
import { RepoName } from "./RepoPicker";

interface Props {
  repo: Repo;
  onClose: () => void;
  onRetry: (fullName: string) => void;
  /** Switch the picker to this repository (once it's ready). */
  onUse: (fullName: string) => void;
}

type StageState = "done" | "current" | "failed" | "pending";

/** A card in the corner following one repository's ingestion, stage by stage. */
export default function IngestionProgress({ repo, onClose, onRetry, onUse }: Props) {
  const ingestion = repo.ingestion;
  const ready = repo.status === "ready";
  const failed = repo.status === "failed";
  const percent = ingestionPercent(repo);

  function stageState(i: number): StageState {
    if (ready || !ingestion || i < ingestion.stage) return "done";
    if (i > ingestion.stage) return "pending";
    return failed ? "failed" : "current";
  }

  return (
    <section className={`ingest-card ${repo.status}`} aria-label={`Ingestion of ${repo.fullName}`}>
      <header className="ingest-head">
        <div className="ingest-title">
          <p className="ingest-eyebrow">{ready ? "Ready" : failed ? "Ingestion stopped" : "Ingesting"}</p>
          <h2>
            <RepoName fullName={repo.fullName} />
          </h2>
        </div>
        <button className="icon-button" onClick={onClose} aria-label="Close" title="Close">
          <Icon name="close" />
        </button>
      </header>

      <div className="ingest-overall">
        <div
          className="progress"
          role="progressbar"
          aria-label="Overall progress"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
        >
          <span style={{ width: `${percent}%` }} />
        </div>
        <p className="ingest-overall-meta">
          <span>{percent}%</span>
          {!ready && ingestion && (
            <span>{failed ? "Stopped" : `Running for ${elapsed(ingestion.startedAt)}`}</span>
          )}
        </p>
      </div>

      <ol className="ingest-stages">
        {STAGES.map((stage, i) => {
          const state = stageState(i);
          const total = stageTotal(repo, i);
          const done = Math.floor(ingestion && i === ingestion.stage ? ingestion.done : 0);
          return (
            <li key={stage.label} className={`ingest-stage ${state}`} aria-current={state === "current" ? "step" : undefined}>
              <span className="ingest-marker" aria-hidden>
                {state === "done" ? (
                  <Icon name="check" />
                ) : state === "failed" ? (
                  <Icon name="close" />
                ) : state === "current" ? (
                  <span className="spinner" />
                ) : (
                  i + 1
                )}
              </span>
              <div className="ingest-stage-text">
                <p className="ingest-stage-label">{stage.label}</p>
                <p className="ingest-stage-detail">
                  {state === "done"
                    ? `${formatCount(total, stage.unit)} ${stage.verb}`
                    : state === "current"
                      ? `${done.toLocaleString()} of ${formatCount(total, stage.unit)} ${stage.verb}`
                      : state === "failed"
                        ? `Stopped at ${done.toLocaleString()} of ${formatCount(total, stage.unit)}`
                        : stage.about}
                </p>
                {state === "current" && (
                  <div className="progress thin" aria-hidden>
                    <span style={{ width: `${Math.min(100, (done / Math.max(1, total)) * 100)}%` }} />
                  </div>
                )}
              </div>
            </li>
          );
        })}
      </ol>

      {failed && ingestion?.error && (
        <div className="ingest-error" role="alert">
          <Icon name="alert" />
          <div>
            <p>{ingestion.error}</p>
            <button className="button-primary" onClick={() => onRetry(repo.fullName)}>
              Retry from “{STAGES[ingestion.stage].label}”
            </button>
          </div>
        </div>
      )}

      {ready && (
        <div className="ingest-ready">
          <p>
            {formatCount(repo.commits, "commit")}, {formatCount(repo.pullRequests, "pull request")} and{" "}
            {formatCount(repo.components, "component")}, ready to ask about.
          </p>
          <button className="button-primary" onClick={() => onUse(repo.fullName)}>
            Ask about it
          </button>
        </div>
      )}

      {!ready && !failed && <p className="ingest-note">This keeps going while you chat.</p>}
    </section>
  );
}
