// Chat history, kept in this browser (localStorage) until the backend stores chats.
// Only this file reads or writes the saved chats, so moving them to the backend later
// changes this file and leaves the components alone.

import { mockResponse } from "./mock";
import type { Selection } from "./sources";
import type { ChatResponse, ProgressStep } from "./types";

export type ChatMessage =
  | { id: string; role: "user"; text: string }
  | { id: string; role: "assistant"; response: ChatResponse; steps?: ProgressStep[] } // steps: how it was found; missing on older chats
  | { id: string; role: "error"; text: string };

export interface Chat {
  id: string;
  /** The first question, shortened. */
  title: string;
  /** ISO times. updatedAt moves with every new message and orders the history. */
  createdAt: string;
  updatedAt: string;
  messages: ChatMessage[];
  /** Pinned chats are listed first. */
  pinned: boolean;
  /** Set when the chat is deleted. A deleted chat is hidden, and can be restored until it is removed for good. */
  deletedAt: string | null;
  /** The project the chat asks about (projects.sql). Missing on older saved chats. */
  project?: number | null;
  /** The sources the chat asks about. Missing on older saved chats: see chatSelection(). */
  selection?: Selection;
  /** The repository the chat asks about ("owner/name"); null for all repositories. Older saved chats
   *  only have this, so chatSelection() reads it when `selection` is missing. */
  repo?: string | null;
}

export interface ChatGroup {
  label: string;
  chats: Chat[];
  /** The group of pinned chats, listed first. */
  pinned?: boolean;
}

/** Deleted chats are removed for good this many days after they were deleted. */
export const DELETED_KEPT_DAYS = 30;

const STORAGE_KEY = "contribution-intelligence.chats.v1";
const TITLE_MAX = 80;
const MINUTE = 60 * 1000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

export function newId(): string {
  // randomUUID only exists on https and localhost.
  return crypto.randomUUID?.() ?? `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

export function chatTitle(question: string): string {
  const text = question.replace(/\s+/g, " ").trim();
  return text.length > TITLE_MAX ? `${text.slice(0, TITLE_MAX - 1).trimEnd()}…` : text;
}

export function newChat(question: string, repo: string | null, selection?: Selection,
                       project?: number | null): Chat {
  const at = new Date().toISOString();
  return {
    id: newId(),
    title: chatTitle(question),
    createdAt: at,
    updatedAt: at,
    messages: [],
    pinned: false,
    deletedAt: null,
    project,
    selection,
    repo,
  };
}

/**
 * The sources a chat is about. Older saved chats only recorded one repository, so their
 * selection is that repository, or everything when they recorded none.
 */
export function chatSelection(chat: Chat): Selection {
  if (chat.selection) return chat.selection;
  return { repos: chat.repo ? [chat.repo] : [], jiraProjects: [] };
}

export function loadChats(): Chat[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw !== null) {
      const chats: unknown = JSON.parse(raw);
      if (Array.isArray(chats)) return withoutExpired(chats as Chat[]);
    }
  } catch {
    // Storage blocked, or the saved data can't be read: start from the examples.
  }
  return exampleChats();
}

export function saveChats(chats: Chat[]): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(chats));
  } catch {
    // Storage full or blocked: the history still works until the page is reloaded.
  }
}

/** Deleted chats, most recently deleted first. */
export function deletedChats(chats: Chat[]): Chat[] {
  return chats.filter((chat) => chat.deletedAt).sort((a, b) => (b.deletedAt ?? "").localeCompare(a.deletedAt ?? ""));
}

/** Whole days left before a deleted chat is removed for good (at least 1). */
export function daysUntilRemoved(chat: Chat, now = Date.now()): number {
  if (!chat.deletedAt) return DELETED_KEPT_DAYS;
  const left = Date.parse(chat.deletedAt) + DELETED_KEPT_DAYS * DAY - now;
  return Math.max(1, Math.ceil(left / DAY));
}

// Drops chats deleted more than DELETED_KEPT_DAYS ago: the soft delete becomes permanent.
function withoutExpired(chats: Chat[], now = Date.now()): Chat[] {
  return chats.filter((chat) => !chat.deletedAt || now - Date.parse(chat.deletedAt) < DELETED_KEPT_DAYS * DAY);
}

/** Whether a chat's title or any of its questions contains the search text. */
export function matchesSearch(chat: Chat, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return (
    chat.title.toLowerCase().includes(q) ||
    chat.messages.some((m) => m.role === "user" && m.text.toLowerCase().includes(q))
  );
}

/**
 * Pinned chats first, then the others by their last message: Today, Yesterday, Previous 7 days,
 * Previous 30 days, Older. Newest first within each group; empty groups are left out.
 */
export function groupChats(chats: Chat[], now = new Date()): ChatGroup[] {
  const dayStart = (daysAgo: number) =>
    new Date(now.getFullYear(), now.getMonth(), now.getDate() - daysAgo).getTime();
  const starts: [string, number][] = [
    ["Today", dayStart(0)],
    ["Yesterday", dayStart(1)],
    ["Previous 7 days", dayStart(7)],
    ["Previous 30 days", dayStart(30)],
    ["Older", -Infinity],
  ];
  const pinned: ChatGroup = { label: "Pinned", chats: [], pinned: true };
  const byDate = starts.map(([label]): ChatGroup => ({ label, chats: [] }));
  for (const chat of [...chats].sort(newestFirst)) {
    if (chat.pinned) {
      pinned.chats.push(chat);
      continue;
    }
    const at = Date.parse(chat.updatedAt);
    const i = starts.findIndex(([, start]) => at >= start);
    byDate[i === -1 ? byDate.length - 1 : i].chats.push(chat);
  }
  return [pinned, ...byDate].filter((group) => group.chats.length > 0);
}

function newestFirst(a: Chat, b: Chat): number {
  return b.updatedAt.localeCompare(a.updatedAt);
}

// Example chats, so the history isn't empty the first time the app opens. Their answers
// are the mock's canned ones, about the made-up acme/payments repository.
function exampleChats(now = Date.now()): Chat[] {
  const todayStart = new Date(now).setHours(0, 0, 0, 0);
  const todayAt = (minutesAgo: number) => Math.max(now - minutesAgo * MINUTE, todayStart + MINUTE);
  const daysAgo = (days: number) => now - days * DAY;
  const examples: [number, string[]][] = [
    [todayAt(20), ["Who is the expert on billing?"]],
    [todayAt(95), ["Which PR added the retry backoff?"]],
    [todayStart - 6 * HOUR, ["What did Ada work on last month?", "Which pull request was that in?"]],
    [daysAgo(3), ["Who knows the billing component best?"]],
    [daysAgo(5), ["Who reviewed the retry backoff pull request?"]],
    [daysAgo(12), ["What has Ada changed in billing/retry.py?"]],
    [daysAgo(45), ["Which pull request introduced retries?"]],
  ];
  return examples.map(([at, questions]) => {
    const time = new Date(at).toISOString();
    return {
      ...newChat(questions[0], "acme/payments"),
      createdAt: time,
      updatedAt: time,
      messages: questions.flatMap((question): ChatMessage[] => [
        { id: newId(), role: "user", text: question },
        { id: newId(), role: "assistant", response: mockResponse(question) },
      ]),
    };
  });
}


/** The project a chat is about, when it was started from one. */
export function chatProject(chat: Chat): number | null {
  return chat.project ?? null;
}
