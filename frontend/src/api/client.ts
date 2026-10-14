// The one function the UI calls. Uses the mock until VITE_USE_MOCK=false is set
// (in frontend/.env.local), then calls the real backend at VITE_API_URL.

import { mockChat } from "./mock";
import type { ChatRequest, ChatResponse } from "./types";

const USE_MOCK = import.meta.env.VITE_USE_MOCK !== "false";
const API_URL = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

export async function askQuestion(request: ChatRequest, signal?: AbortSignal): Promise<ChatResponse> {
  if (USE_MOCK) return mockChat(request, signal);

  const res = await fetch(`${API_URL}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    signal,
  });
  if (!res.ok) {
    const detail = await res.text().catch(() => "");
    throw new Error(`Request failed (${res.status})${detail ? `: ${detail}` : ""}`);
  }
  return (await res.json()) as ChatResponse;
}
