import { useEffect, useState } from "react";
import type { ProgressStep } from "./api/types";
import Icon from "./Icon";

// The backend's steps for one question (POST /chat/stream): live while it works, then kept
// with the answer as "How this answer was found".

/** Seconds since this component mounted, updated a few times a second. */
function useElapsed(): number {
  const [start] = useState(() => Date.now());
  const [now, setNow] = useState(start);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 100);
    return () => clearInterval(timer);
  }, []);
  return (now - start) / 1000;
}

function seconds(n: number): string {
  return `${n.toFixed(1)}s`;
}

function DoneStep({ step }: { step: ProgressStep }) {
  return (
    <li className="step done">
      <span className="step-marker" aria-hidden>
        <Icon name="check" />
      </span>
      <span className="step-text">
        <span className="step-label">{step.label}</span>
        {step.detail && <span className="step-detail">{step.detail}</span>}
      </span>
      <span className="step-time">{seconds(step.seconds)}</span>
    </li>
  );
}

function RunningStep({ label }: { label: string }) {
  const elapsed = useElapsed();
  return (
    <li className="step running">
      <span className="step-marker" aria-hidden>
        <span className="spinner" />
      </span>
      <span className="step-text">
        <span className="step-label">{label}…</span>
      </span>
      <span className="step-time">{seconds(elapsed)}</span>
    </li>
  );
}

/** Shown while the answer is being prepared: the finished steps, then the one running now. */
export function LiveProgress({ steps, next }: { steps: ProgressStep[]; next: string | null }) {
  return (
    <ol className="steps" aria-live="polite" aria-label="What the assistant is doing">
      {steps.map((s, i) => (
        <DoneStep key={i} step={s} />
      ))}
      {/* Keyed by position, so each running step's timer starts from zero. */}
      {next && <RunningStep key={`${steps.length}-${next}`} label={next} />}
    </ol>
  );
}

/** Kept with each answer, closed until clicked. */
export function StepsSummary({ steps }: { steps: ProgressStep[] }) {
  if (steps.length === 0) return null;
  const total = steps.reduce((sum, s) => sum + s.seconds, 0);
  return (
    <details className="steps-summary">
      <summary>
        <Icon name="layers" />
        <span>How this answer was found</span>
        <span className="steps-summary-meta">
          {steps.length} steps · {seconds(total)}
        </span>
        <Icon name="chevron" />
      </summary>
      <ol className="steps">
        {steps.map((s, i) => (
          <DoneStep key={i} step={s} />
        ))}
      </ol>
    </details>
  );
}
