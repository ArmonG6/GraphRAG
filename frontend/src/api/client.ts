// The one function the UI calls. Uses the mock until VITE_USE_MOCK=false is set
// (in frontend/.env.local), then calls the real backend at VITE_API_URL.

import { mockChat } from "./mock";
import type { ChatRequest, ChatResponse, ProgressEvent } from "./types";

const USE_MOCK = import.meta.env.VITE_USE_MOCK !== "false";
export const API_URL = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

/** Called with each event before the final answer: steps, then the answer's text as it is written. */
export type OnProgress = (event: Exclude<ProgressEvent, { type: "answer" | "error" }>) => void;

async function failure(res: Response): Promise<Error> {
  const detail = await res.text().catch(() => "");
  return new Error(`Request failed (${res.status})${detail ? `: ${detail}` : ""}`);
}

/** The plain endpoint: no progress, one JSON answer. */
async function askPlain(request: ChatRequest, signal?: AbortSignal): Promise<ChatResponse> {
  const res = await fetch(`${API_URL}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    signal,
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as ChatResponse;
}

/**
 * Ask a question. With `onProgress`, the backend's steps are reported live (POST /chat/stream);
 * a backend without that endpoint falls back to POST /chat.
 */
export async function askQuestion(
  request: ChatRequest,
  signal?: AbortSignal,
  onProgress?: OnProgress,
): Promise<ChatResponse> {
  if (USE_MOCK) return mockChat(request, signal, onProgress);
  if (!onProgress) return askPlain(request, signal);

  const res = await fetch(`${API_URL}/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    signal,
  });
  if (res.status === 404 || res.status === 405) return askPlain(request, signal); // older backend
  if (!res.ok || !res.body) throw await failure(res);

  // NDJSON: one event per line. A chunk can end mid-line, so keep the remainder.
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffered = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (value) buffered += value;
    const lines = buffered.split("\n");
    buffered = done ? "" : lines.pop()!;
    for (const line of lines) {
      if (!line.trim()) continue;
      const event = JSON.parse(line) as ProgressEvent;
      if (event.type === "answer") return event.response;
      if (event.type === "error") throw new Error(event.message);
      onProgress(event);
    }
    if (done) throw new Error("The connection closed before the answer arrived.");
  }
}
