import { useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { askQuestion } from "./api/client";
import { splitAnswer } from "./api/citations";
import type { ChatResponse, ChatTurn, Citation } from "./api/types";
import Graph from "./Graph";

type Message =
  | { id: number; role: "user"; text: string }
  | { id: number; role: "assistant"; response: ChatResponse }
  | { id: number; role: "error"; text: string };

const SUGGESTIONS = ["What did Ada work on?", "Who is the expert on billing?", "Which PR added retries?"];

let nextId = 0;

export default function App() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const bottomRef = useRef<HTMLDivElement>(null);
  const requestRef = useRef<AbortController | null>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, loading]);

  // Called while an answer types out, so the newest text stays in view.
  function scrollToBottom() {
    bottomRef.current?.scrollIntoView({ block: "end" });
  }

  async function send(question: string) {
    question = question.trim();
    if (!question || loading) return;

    const history: ChatTurn[] = messages.flatMap((m): ChatTurn[] =>
      m.role === "user"
        ? [{ role: "user", content: m.text }]
        : m.role === "assistant"
          ? [{ role: "assistant", content: m.response.answer }]
          : [],
    );

    setMessages((prev) => [...prev, { id: nextId++, role: "user", text: question }]);
    setInput("");
    setLoading(true);
    const controller = new AbortController();
    requestRef.current = controller;
    try {
      const response = await askQuestion({ question, history }, controller.signal);
      setMessages((prev) => [...prev, { id: nextId++, role: "assistant", response }]);
    } catch (err) {
      if (controller.signal.aborted) return; // cancelled by "New chat"
      const text = err instanceof Error ? err.message : String(err);
      setMessages((prev) => [...prev, { id: nextId++, role: "error", text }]);
    } finally {
      if (requestRef.current === controller) {
        requestRef.current = null;
        setLoading(false);
      }
    }
  }

  function newChat() {
    requestRef.current?.abort();
    requestRef.current = null;
    setMessages([]);
    setInput("");
    setLoading(false);
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    send(input);
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send(input);
    }
  }

  return (
    <div className="app">
      <header className="header">
        <div className="logo">CGI</div>
        <div>
          <h1>Contribution Intelligence</h1>
          <p className="subtitle">Ask who works on what, who knows what, and what changed.</p>
        </div>
        <button className="new-chat" onClick={newChat} disabled={messages.length === 0 && !loading}>
          <span aria-hidden>+</span> New chat
        </button>
      </header>

      <div className="messages">
        <div className="messages-inner">
          {messages.length === 0 && (
            <div className="empty">
              <h2>What do you want to know?</h2>
              <p>Every answer links back to the commits, PRs and people behind it.</p>
              <div className="suggestions">
                {SUGGESTIONS.map((s) => (
                  <button key={s} className="suggestion" onClick={() => send(s)}>
                    {s}
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map((m) =>
            m.role === "user" ? (
              <div key={m.id} className="message user">
                <div className="bubble">{m.text}</div>
              </div>
            ) : m.role === "error" ? (
              <div key={m.id} className="message assistant error">
                <div className="bubble">{m.text}</div>
              </div>
            ) : (
              <AssistantMessage key={m.id} response={m.response} onGrow={scrollToBottom} />
            ),
          )}

          {loading && (
            <div className="message assistant">
              <div className="bubble">
                <span className="typing" aria-label="Thinking">
                  <span />
                  <span />
                  <span />
                </span>
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>
      </div>

      <div className="composer">
        <form onSubmit={onSubmit}>
          <textarea
            rows={1}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={onKeyDown}
            placeholder="Ask about contributors, commits or components…"
          />
          <button className="send" disabled={loading || !input.trim()}>
            Send
          </button>
        </form>
      </div>
    </div>
  );
}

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

function AssistantMessage({ response, onGrow }: { response: ChatResponse; onGrow: () => void }) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const omitted = Object.entries(response.omitted);

  // Words and whitespace become separate tokens; citations stay whole.
  const tokens = useMemo(() => answerTokens(response), [response]);

  // Typewriter: reveal a couple of tokens per tick until the answer is complete.
  const [shown, setShown] = useState(() => (prefersReducedMotion() ? tokens.length : 0));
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
