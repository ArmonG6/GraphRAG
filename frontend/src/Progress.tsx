import { type ReactNode, useEffect, useState } from "react";
import type { Evidence, ProgressStep, ToolCall } from "./api/types";
import Icon from "./Icon";
import { type ChipContext, EvidenceCheck, formatMs, StepLookups, WhyButton } from "./Lookups";

// The backend's steps for one question (POST /chat/stream): live while it works, then kept
// with the answer as "How this answer was found", each step with the lookups it made.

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

/** A finished step. `reason`, if given, sits behind a "Why?" after the detail (the classifier's, for its step). */
function DoneStep({ step, reason, children }: { step: ProgressStep; reason?: string | null; children?: ReactNode }) {
  const [showWhy, setShowWhy] = useState(false);
  return (
    <li className="step done">
      <span className="step-marker" aria-hidden>
        <Icon name="check" />
      </span>
      <div className="step-text">
        <span className="step-label">{step.label}</span>
        {(step.detail || reason) && (
          <span className="step-detail">
            {step.detail}
            {reason && <WhyButton open={showWhy} onClick={() => setShowWhy((s) => !s)} />}
          </span>
        )}
        {showWhy && <p className="why-text">{reason}</p>}
        {children}
      </div>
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

/**
 * Kept with each answer, closed until clicked: the steps, the lookups each one made (the
 * evidence pack), and a check that every cited fact came from a lookup. Answers saved before
 * steps or evidence existed show what they have.
 */
export function StepsSummary({
  steps,
  evidence,
  live,
  chips,
  defaultOpen = false,
  onOpenChange,
}: {
  steps: ProgressStep[];
  /** The finished answer's evidence pack. */
  evidence?: Evidence;
  /** While the answer streams in, before the evidence arrives: the lookups so far and the route's reason. */
  live?: { lookups: ToolCall[]; routeReason: string | null };
  chips: ChipContext;
  /** Open from the start: it was open while the answer streamed in, so it stays open. */
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(defaultOpen);
  if (steps.length === 0 && !evidence) return null;
  const calls = evidence?.tool_calls ?? live?.lookups ?? [];
  const routeReason = evidence ? evidence.route_reason : live?.routeReason;
  const shownSteps = new Set(steps.map((s) => s.step));
  // Lookups whose step isn't listed, e.g. an answer from POST /chat, which has no steps.
  const loose = calls.filter((call) => !shownSteps.has(call.step));
  const total =
    steps.length > 0
      ? seconds(steps.reduce((sum, s) => sum + s.seconds, 0))
      : formatMs(calls.reduce((sum, call) => sum + call.duration_ms, 0));
  const meta = [
    steps.length > 0 && `${steps.length} steps`,
    (evidence || live) && (calls.length === 1 ? "1 lookup" : `${calls.length} lookups`),
    total,
  ].filter(Boolean);

  return (
    <details
      className="steps-summary"
      open={open}
      onToggle={(e) => {
        const isOpen = e.currentTarget.open;
        setOpen(isOpen);
        onOpenChange?.(isOpen);
      }}
    >
      <summary>
        <Icon name="layers" />
        <span>How this answer was found</span>
        <span className="steps-summary-meta">{meta.join(" · ")}</span>
        <Icon name="chevron" />
      </summary>
      <div className="steps-summary-body">
        {steps.length > 0 && (
          <ol className="steps">
            {steps.map((s, i) => (
              <DoneStep key={i} step={s} reason={s.step === "classify" ? routeReason : null}>
                <StepLookups calls={calls.filter((call) => call.step === s.step)} chips={chips} />
              </DoneStep>
            ))}
          </ol>
        )}
        <StepLookups calls={loose} chips={chips} />
        {evidence && <EvidenceCheck evidence={evidence} chips={chips} />}
      </div>
    </details>
  );
}
