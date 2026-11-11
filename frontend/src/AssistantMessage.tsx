import { useEffect, useMemo, useState } from "react";
import { splitAnswer } from "./api/citations";
import type { ChatResponse, Citation, ProgressStep, ToolCall } from "./api/types";
import CitationChip from "./Chip";
import Graph from "./Graph";
import type { ChipContext } from "./Lookups";
import WhyThesePeople from "./People";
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

// fresh: the token was just revealed, so it fades in; tokens already on screen don't fade again.
function TokenView({
  token,
  fresh,
  selectedId,
  onToggle,
}: {
  token: Token;
  fresh: boolean;
  selectedId?: string | null;
  onToggle?: (id: string) => void;
}) {
  const fade = fresh ? "word-in" : undefined;
  if (token.type === "text") {
    return token.bold ? <strong className={fade}>{token.text}</strong> : <span className={fade}>{token.text}</span>;
  }
  const { citation } = token;
  return (
    <CitationChip
      citation={citation}
      active={selectedId === citation.ref_id}
      onClick={onToggle && (() => onToggle(citation.ref_id))}
      className={fade}
    />
  );
}

// While the answer streams in, the text can end mid-way through a tag ("[Contrib") or a bold
// ("**main"): hold back the unfinished tag, and close the bold so it shows bold already.
function draftAnswer(text: string): string {
  const trimmed = text.replace(/\[[A-Za-z]*\d*$/, "");
  return (trimmed.split("**").length - 1) % 2 === 1 ? `${trimmed}**` : trimmed;
}

// Pace: one word or space every TICK_MS (about 14 words a second), whether the words arrive
// in bursts from the model or all at once. Far behind (a long answer), it goes a little faster
// so the reader isn't kept waiting.
const TICK_MS = 35;

function prefersReducedMotion() {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

function stepFor(behind: number): number {
  return behind > 80 ? 3 : behind > 30 ? 2 : 1;
}

/** How many of `total` tokens to show: counts up from `start` at a steady pace, following `total` as it grows. */
function useReveal(total: number, start: number): number {
  const [shown, setShown] = useState(() => (prefersReducedMotion() ? total : Math.min(start, total)));
  useEffect(() => {
    if (shown >= total) return;
    if (prefersReducedMotion()) {
      setShown(total);
      return;
    }
    const timer = setTimeout(() => setShown((n) => Math.min(total, n + stepFor(total - n))), TICK_MS);
    return () => clearTimeout(timer);
  }, [shown, total]);
  return Math.min(shown, total);
}

/** How a follow-up was read: shown above its answer, from the moment the answer starts streaming. */
function UnderstoodAs({ question }: { question: string | null | undefined }) {
  if (!question) return null;
  return (
    <p className="understood" title="This follow-up was rewritten from the chat so far, then answered as this question.">
      Understood as: “{question}”
    </p>
  );
}

/**
 * The answer as the model writes it, before the checked answer replaces it. Words arrive in
 * bursts and are shown at a steady pace; `onShown` reports how far it got, so the final answer
 * carries on from there. The steps so far stay above it, with their lookups; `onStepsOpen`
 * reports whether they were opened, so the final answer keeps them open.
 */
export function LiveAnswer({
  text,
  citations,
  understoodAs,
  steps,
  lookups,
  routeReason,
  onStepsOpen,
  onShown,
  onGrow,
}: {
  text: string;
  citations: Record<string, Citation>;
  understoodAs: string | null;
  steps: ProgressStep[];
  lookups: ToolCall[];
  routeReason: string | null;
  onStepsOpen: (open: boolean) => void;
  onShown: (tokens: number) => void;
  onGrow: () => void;
}) {
  const tokens = useMemo(
    () => answerTokens({ answer: draftAnswer(text), citations, nodes: [], edges: [], omitted: {} }),
    [text, citations],
  );
  const shown = useReveal(tokens.length, 0);
  // The facts cited so far, as the finished answer lists only the facts it cites: the lookups'
  // chips then grow with the text instead of showing every fact the answer may cite.
  const cited = useMemo(
    () =>
      Object.fromEntries(
        tokens.slice(0, shown).flatMap((t) => (t.type === "citation" ? [[t.citation.label, t.citation]] : [])),
      ),
    [tokens, shown],
  );

  useEffect(() => {
    onShown(shown);
    onGrow();
  }, [shown, onShown, onGrow]);

  return (
    <div className="message assistant">
      <div className="bubble" aria-busy="true">
        <UnderstoodAs question={understoodAs} />
        {/* No graph yet, so its chips can't be clicked until the answer is done. */}
        <StepsSummary
          steps={steps}
          live={{ lookups, routeReason }}
          chips={{ citations: cited, selectedId: null }}
          onOpenChange={onStepsOpen}
        />
        <p className="answer">
          {tokens.slice(0, shown).map((token, i) => (
            <TokenView key={i} token={token} fresh />
          ))}
          <span className="caret" aria-hidden />
        </p>
      </div>
    </div>
  );
}

// animate: type the answer out. Only a new answer does; one reopened from the history shows at once.
// startAt: words already shown while it streamed in, so the typing carries on from there.
// stepsOpen: "How this answer was found" was opened while it streamed in, so it starts open.
export default function AssistantMessage({
  response,
  steps,
  animate,
  startAt = 0,
  stepsOpen = false,
  onGrow,
}: {
  response: ChatResponse;
  /** How the answer was found; empty for answers saved before steps were kept. */
  steps: ProgressStep[];
  animate: boolean;
  startAt?: number;
  stepsOpen?: boolean;
  onGrow: () => void;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const omitted = Object.entries(response.omitted);

  // Words and whitespace become separate tokens; citations stay whole.
  const tokens = useMemo(() => answerTokens(response), [response]);

  // Typewriter: reveal the tokens at the same pace as the live answer until it is complete.
  const [firstShown] = useState(() => (animate ? startAt : tokens.length)); // on screen before this mounted
  const shown = useReveal(tokens.length, firstShown);
  const done = shown >= tokens.length;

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
  // Chips in the steps and the notes select facts the same way the answer's do.
  const chips: ChipContext = { citations: response.citations, selectedId, onToggle: toggle };

  return (
    <div className="message assistant">
      <div className="bubble">
        <UnderstoodAs question={response.understood_as} />
        {/* Shown from the start, so the steps stay in view while the answer types out. */}
        <StepsSummary steps={steps} evidence={response.evidence} chips={chips} defaultOpen={stepsOpen} />
        <p className="answer">
          {tokens.slice(0, shown).map((token, i) => (
            <TokenView key={i} token={token} fresh={i >= firstShown} selectedId={selectedId} onToggle={toggle} />
          ))}
          {!done && <span className="caret" aria-hidden />}
        </p>

        {done && (
          <div className="reveal">
            <WhyThesePeople people={response.evidence?.people ?? []} chips={chips} />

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
