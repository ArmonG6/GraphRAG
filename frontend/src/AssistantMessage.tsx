import { useEffect, useMemo, useState } from "react";
import { splitAnswer } from "./api/citations";
import type { ChatResponse, Citation, ProgressStep } from "./api/types";
import Graph from "./Graph";
import { StepsSummary } from "./Progress";

type Token = { type: "text"; text: string; bold: boolean } | { type: "citation"; citation: Citation };

// The model writes light Markdown: "- " list items, **bold** and the odd "#" heading.
// List markers become bullets and heading marks are dropped; line breaks are kept by
// the .answer style. An unmatched "**" stays as text rather than bolding everything after it.
function answerTokens(response: ChatResponse): Token[] {
  const answer = response.answer.replace(/^#{1,6}\s+/gm, "").replace(/^(\s*)[-*]\s+/gm, "$1• ");
  const balanced = (answer.split("**").length - 1) % 2 === 0;
  let bold = false;
  return splitAnswer(answer, response.citations).flatMap((part): Token[] => {
    if (part.type === "citation") return [part];
    const pieces = balanced ? part.text.split("**") : [part.text];
    return pieces.flatMap((piece, i) => {
      if (i > 0) bold = !bold;
      return piece
        .split(/(\s+)/)
        .filter(Boolean)
        .map((text): Token => ({ type: "text", text, bold }));
    });
  });
}

// The answer already names each person, file and component in words, so their chips
// show only an icon; commits and PRs show their short ID.
function ChipLabel({ citation }: { citation: Citation }) {
  switch (citation.kind) {
    case "commit":
      return <>{citation.ref_id.slice(0, 7)}</>;
    case "pr":
      return <>#{citation.ref_id.split("#").pop()}</>;
    case "row":
      return <>{citation.label.replace(/^Row/, "row ")}</>;
    case "component":
      // Named, like a commit's short SHA: several folder icons in a row couldn't be told apart.
      return (
        <>
          <ChipIcon kind="component" />
          {citation.title || citation.ref_id.split(":").pop()}
        </>
      );
    default:
      return <ChipIcon kind={citation.kind} />;
  }
}

function ChipIcon({ kind }: { kind: "contributor" | "component" | "file" }) {
  return (
    <svg viewBox="0 0 16 16" aria-hidden>
      {kind === "contributor" ? (
        <>
          <circle cx="8" cy="5" r="2.75" />
          <path d="M2.75 14c.6-2.9 2.6-4.5 5.25-4.5s4.65 1.6 5.25 4.5" />
        </>
      ) : kind === "file" ? (
        <>
          <path d="M4 1.75h5l3 3v9.5H4z" />
          <path d="M9 1.75v3h3" />
        </>
      ) : (
        <path d="M1.75 4.25h4.5l1.5 1.5h6.5v8H1.75z" />
      )}
    </svg>
  );
}

const TOKENS_PER_TICK = 2;
const TICK_MS = 35;

function prefersReducedMotion() {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

// animate: type the answer out. Only a new answer does; one reopened from the history shows at once.
export default function AssistantMessage({
  response,
  steps,
  animate,
  onGrow,
}: {
  response: ChatResponse;
  /** How the answer was found; empty for answers saved before steps were kept. */
  steps: ProgressStep[];
  animate: boolean;
  onGrow: () => void;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const omitted = Object.entries(response.omitted);

  // Words and whitespace become separate tokens; citations stay whole.
  const tokens = useMemo(() => answerTokens(response), [response]);

  // Typewriter: reveal a couple of tokens per tick until the answer is complete.
  const [shown, setShown] = useState(() => (animate && !prefersReducedMotion() ? 0 : tokens.length));
  const done = shown >= tokens.length;

  useEffect(() => {
    if (done) return;
    const timer = setTimeout(() => setShown((n) => n + TOKENS_PER_TICK), TICK_MS);
    return () => clearTimeout(timer);
  }, [shown, done]);

  useEffect(() => {
    onGrow();
  }, [shown, done, onGrow]);

  const citationsById = useMemo(
    () => new Map(Object.values(response.citations).map((c) => [c.ref_id, c])),
    [response],
  );
  const selectedNode = response.nodes.find((n) => n.id === selectedId);
  const selectedCitation = selectedId ? citationsById.get(selectedId) : undefined;

  function toggle(id: string) {
    setSelectedId((current) => (current === id ? null : id));
  }

  return (
    <div className="message assistant">
      <div className="bubble">
        <p className="answer">
          {tokens.slice(0, shown).map((token, i) =>
            token.type === "text" ? (
              token.bold ? (
                <strong key={i}>{token.text}</strong>
              ) : (
                <span key={i}>{token.text}</span>
              )
            ) : (
              <button
                key={i}
                className={`chip chip-${token.citation.kind}${selectedId === token.citation.ref_id ? " active" : ""}`}
                onClick={() => toggle(token.citation.ref_id)}
                title={token.citation.title}
                aria-label={`${token.citation.kind}: ${token.citation.title}`}
              >
                <ChipLabel citation={token.citation} />
              </button>
            ),
          )}
          {!done && <span className="caret" aria-hidden />}
        </p>

        {done && (
          <div className="reveal">
            <StepsSummary steps={steps} />

            {selectedId && (
              <dl className="detail">
                <dt>{selectedCitation?.kind ?? selectedNode?.kind}</dt>
                <dd>{selectedCitation?.title ?? selectedNode?.label}</dd>
                <dt>ID</dt>
                <dd>{selectedId}</dd>
              </dl>
            )}

            <Graph nodes={response.nodes} edges={response.edges} selectedId={selectedId} onSelect={setSelectedId} />

            {omitted.length > 0 && (
              <div className="meta">
                Some results were left out for length: {omitted.map(([k, n]) => `${n} ${k}`).join(", ")}.
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
