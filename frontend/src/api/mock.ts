// Canned responses used until the backend exposes POST /chat. IDs follow the
// real formats (full 40-char SHA, "owner/repo#N", "owner/repo:path") so UI code
// written against them keeps working on real data.
//
// Questions are matched by keyword:
//   "expert" / "who knows"  -> expertise answer
//   "pr" / "pull request"   -> PR and review answer
//   "error"                 -> rejects, to test error handling
//   anything else           -> "what did Ada work on" answer

import type { OnProgress } from "./client";
import type { ChatRequest, ChatResponse } from "./types";

const REPO = "acme/payments";

const ADA = "github:1001";
const BEN = "github:1002";
const SHA_RETRY = "3f9a2c7e1b5d48a6c0e2f4b7d9a1c3e5f7b9d2a4";
const SHA_IDEMP = "8b1d4e6f0a2c35b7d9e1f3a5c7e9b1d3f5a7c9e2";
const PR_42 = `${REPO}#42`;
const COMP_BILLING = `${REPO}:billing`;
const FILE_RETRY = `${REPO}:billing/retry.py`;

const workResponse: ChatResponse = {
  answer:
    "[Contributor1] has mostly worked on the [Component1] component recently. " +
    "They added exponential backoff to payment retries in [Commit1] and made " +
    "charge requests idempotent in [Commit2]. Both changes touch [File1].",
  citations: {
    Contributor1: { label: "Contributor1", kind: "contributor", ref_id: ADA, title: "Ada Park" },
    Component1: { label: "Component1", kind: "component", ref_id: COMP_BILLING, title: "billing" },
    Commit1: { label: "Commit1", kind: "commit", ref_id: SHA_RETRY, title: "Add exponential backoff to payment retries" },
    Commit2: { label: "Commit2", kind: "commit", ref_id: SHA_IDEMP, title: "Make charge requests idempotent" },
    File1: { label: "File1", kind: "file", ref_id: FILE_RETRY, title: "billing/retry.py" },
  },
  nodes: [
    { id: ADA, kind: "contributor", label: "Ada Park" },
    { id: SHA_RETRY, kind: "commit", label: "Add exponential backoff…" },
    { id: SHA_IDEMP, kind: "commit", label: "Make charge requests idempotent" },
    { id: FILE_RETRY, kind: "file", label: "billing/retry.py" },
    { id: COMP_BILLING, kind: "component", label: "billing" },
  ],
  edges: [
    { source: ADA, target: SHA_RETRY, type: "AUTHORED", properties: {} },
    { source: ADA, target: SHA_IDEMP, type: "AUTHORED", properties: {} },
    { source: SHA_RETRY, target: FILE_RETRY, type: "MODIFIES", properties: {} },
    { source: SHA_IDEMP, target: FILE_RETRY, type: "MODIFIES", properties: {} },
    { source: SHA_RETRY, target: COMP_BILLING, type: "TOUCHES", properties: {} },
  ],
  omitted: { commits: 3 },
};

const expertResponse: ChatResponse = {
  answer:
    "[Contributor1] is the strongest match for [Component1]: 14 commits and 6 reviews " +
    "there in the last six months. [Contributor2] has also contributed, mainly through reviews.",
  citations: {
    Contributor1: { label: "Contributor1", kind: "contributor", ref_id: ADA, title: "Ada Park" },
    Contributor2: { label: "Contributor2", kind: "contributor", ref_id: BEN, title: "Ben Osei" },
    Component1: { label: "Component1", kind: "component", ref_id: COMP_BILLING, title: "billing" },
  },
  nodes: [
    { id: ADA, kind: "contributor", label: "Ada Park" },
    { id: BEN, kind: "contributor", label: "Ben Osei" },
    { id: COMP_BILLING, kind: "component", label: "billing" },
  ],
  edges: [
    { source: ADA, target: COMP_BILLING, type: "EXPERT_IN", properties: { score: 0.91 } },
    { source: BEN, target: COMP_BILLING, type: "CONTRIBUTED_TO", properties: { commit_count: 2, review_count: 9 } },
  ],
  omitted: {},
};

const prResponse: ChatResponse = {
  answer:
    "[PR1] introduced the retry backoff. It was opened by [Contributor1], includes " +
    "[Commit1], and was approved by [Contributor2].",
  citations: {
    PR1: { label: "PR1", kind: "pr", ref_id: PR_42, title: "Retry failed charges with backoff" },
    Contributor1: { label: "Contributor1", kind: "contributor", ref_id: ADA, title: "Ada Park" },
    Contributor2: { label: "Contributor2", kind: "contributor", ref_id: BEN, title: "Ben Osei" },
    Commit1: { label: "Commit1", kind: "commit", ref_id: SHA_RETRY, title: "Add exponential backoff to payment retries" },
  },
  nodes: [
    { id: PR_42, kind: "pr", label: "#42 Retry failed charges with backoff" },
    { id: ADA, kind: "contributor", label: "Ada Park" },
    { id: BEN, kind: "contributor", label: "Ben Osei" },
    { id: SHA_RETRY, kind: "commit", label: "Add exponential backoff…" },
  ],
  edges: [
    { source: ADA, target: PR_42, type: "OPENED", properties: {} },
    { source: BEN, target: PR_42, type: "REVIEWED", properties: { states: ["APPROVED"] } },
    { source: PR_42, target: SHA_RETRY, type: "INCLUDES", properties: {} },
  ],
  omitted: {},
};

function pickResponse(question: string): ChatResponse {
  const q = question.toLowerCase();
  if (q.includes("error")) throw new Error("Mock error: the backend could not answer this question.");
  if (q.includes("expert") || q.includes("who knows")) return expertResponse;
  if (/\bprs?\b/.test(q) || q.includes("pull request")) return prResponse;
  return workResponse;
}

/** The canned answer to a question, copied so callers can't change the originals. */
export function mockResponse(question: string): ChatResponse {
  return structuredClone(pickResponse(question));
}

type MockStep = { step: string; label: string; detail: string; seconds: number; next: string | null };

function count(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

/** The steps the real backend reports (backend/app/llm/progress.py), worded for the canned answer. */
function mockSteps(question: string, response: ChatResponse): MockStep[] {
  const nodes = (kind: string) => response.nodes.filter((n) => n.kind === kind).length;
  const facts = Object.keys(response.citations).length;
  const q = question.toLowerCase();
  const topical = /\bprs?\b/.test(q) || q.includes("pull request");
  const [lookup, detail] = topical
    ? ["Searched commits and pull requests by meaning", `found ${count(nodes("commit"), "commit")} and ${count(nodes("pr"), "pull request")}`]
    : ["Looked up the contribution graph", `found ${count(nodes("contributor"), "contributor")}`];
  return [
    {
      step: "classify",
      label: "Understood your question",
      detail: topical ? 'looking for work on "retry backoff"' : 'looking up the "billing" component',
      seconds: 1.1,
      next: topical ? "Searching commits and pull requests" : "Looking up the contribution graph",
    },
    { step: topical ? "retrieve_topical" : "retrieve_structural", label: lookup, detail, seconds: 0.6, next: "Gathering the evidence" },
    { step: "assemble", label: "Gathered the evidence", detail: `${count(facts, "fact")}, each with a source`, seconds: 0.1, next: "Writing the answer" },
    { step: "generate", label: "Wrote the answer", detail: `cites ${count(facts, "source")}`, seconds: 1.8, next: null },
  ];
}

// Scales the steps' times, so the demo moves along faster than a real question.
const MOCK_SPEED = 0.5;

// Time between the answer's words while it streams in.
const TOKEN_MS = 40;

export function mockChat(request: ChatRequest, signal?: AbortSignal, onProgress?: OnProgress): Promise<ChatResponse> {
  return new Promise((resolve, reject) => {
    const timers: ReturnType<typeof setTimeout>[] = [];
    signal?.addEventListener("abort", () => {
      timers.forEach(clearTimeout);
      reject(new DOMException("Aborted", "AbortError"));
    });

    let response: ChatResponse;
    try {
      response = mockResponse(request.question);
    } catch (err) {
      timers.push(setTimeout(() => reject(err), 600)); // fail after a short wait, like a real request
      return;
    }

    onProgress?.({ type: "start", next: "Understanding your question" });
    const at = (ms: number, run: () => void) => timers.push(setTimeout(run, ms));
    let ms = 0;
    for (const step of mockSteps(request.question, response)) {
      if (step.step === "generate") {
        // The answer streams in a few words at a time, like the real model, then its step ends.
        for (const piece of response.answer.match(/\S+\s*|\s+/g) ?? []) {
          ms += TOKEN_MS;
          at(ms, () => onProgress?.({ type: "token", text: piece }));
        }
      } else {
        ms += step.seconds * 1000 * MOCK_SPEED;
      }
      at(ms, () => {
        onProgress?.({ type: "step", ...step });
        if (step.step === "assemble") onProgress?.({ type: "citations", citations: response.citations });
        if (step.next === null) resolve(response);
      });
    }
  });
}
