// The repositories the app can answer about. Mock data until the backend lists them.
// presmihaylov/todocheck's description, language and counts are real (from the team's
// Postgres and graph); its sync time and the acme/* repositories are made up.

export type RepoStatus = "ready" | "ingesting" | "failed";

export interface Repo {
  /** "owner/name", the same form as the backend's repo filter. */
  fullName: string;
  description: string;
  language: string | null;
  commits: number;
  pullRequests: number;
  /** Top-level folders, plus "(root)" for top-level files. */
  components: number;
  /** ISO time the last ingestion finished; null if it never has. */
  lastSyncedAt: string | null;
  status: RepoStatus;
}

const SELECTED_KEY = "contribution-intelligence.repo.v1";
const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;

export function listRepos(now = Date.now()): Repo[] {
  const ago = (ms: number) => new Date(now - ms).toISOString();
  return [
    {
      fullName: "presmihaylov/todocheck",
      description: "A static code analyser for annotated TODO comments",
      language: "Go",
      commits: 184,
      pullRequests: 141,
      components: 19,
      lastSyncedAt: ago(2 * DAY),
      status: "ready",
    },
    {
      fullName: "acme/payments",
      description: "Charges, retries and billing for the payments platform",
      language: "Python",
      commits: 1248,
      pullRequests: 312,
      components: 14,
      lastSyncedAt: ago(5 * HOUR),
      status: "ready",
    },
    {
      fullName: "acme/web-dashboard",
      description: "Customer dashboard for payments and reports",
      language: "TypeScript",
      commits: 863,
      pullRequests: 205,
      components: 11,
      lastSyncedAt: ago(DAY + 3 * HOUR),
      status: "ready",
    },
    {
      fullName: "acme/mobile-app",
      description: "The iOS and Android app",
      language: "Kotlin",
      commits: 540,
      pullRequests: 97,
      components: 9,
      lastSyncedAt: ago(9 * DAY),
      status: "ready",
    },
  ];
}

// Example questions for the empty screen. todocheck's are ones we've checked on the real data;
// acme/payments' match the mock answers.
const SUGGESTIONS: Record<string, string[]> = {
  "presmihaylov/todocheck": [
    "Who is the expert on the checker component?",
    "What has Preslav worked on?",
    "Who worked on Jira API token authentication?",
  ],
  "acme/payments": ["What did Ada work on?", "Who is the expert on billing?", "Which PR added retries?"],
  "acme/web-dashboard": [
    "Who is the expert on the charts component?",
    "What did Ben work on last month?",
    "Which PR added dark mode?",
  ],
  "acme/mobile-app": [
    "Who knows the offline sync code best?",
    "Who reviewed the login screen changes?",
    "What has Ada worked on recently?",
  ],
};

const ALL_REPOS_SUGGESTIONS = ["What has Preslav worked on?", "Who is the expert on billing?", "Which PR added retries?"];

/** Example questions for a repository, or for all of them (null). */
export function suggestionsFor(repo: string | null): string[] {
  return (repo && SUGGESTIONS[repo]) || ALL_REPOS_SUGGESTIONS;
}

/** The repository picked last time: null for all repositories. */
export function loadSelectedRepo(): string | null {
  try {
    const saved = localStorage.getItem(SELECTED_KEY);
    if (saved) return saved === "all" ? null : saved;
  } catch {
    // Storage blocked: fall through to the default.
  }
  return listRepos()[0]?.fullName ?? null;
}

export function saveSelectedRepo(repo: string | null): void {
  try {
    localStorage.setItem(SELECTED_KEY, repo ?? "all");
  } catch {
    // Storage blocked: the choice lasts until the page is reloaded.
  }
}

/** "just now", "5 hours ago", "yesterday", "9 days ago". */
export function timeAgo(iso: string, now = Date.now()): string {
  const ms = now - Date.parse(iso);
  if (ms < HOUR) return "just now";
  if (ms < DAY) {
    const hours = Math.floor(ms / HOUR);
    return hours === 1 ? "1 hour ago" : `${hours} hours ago`;
  }
  const days = Math.floor(ms / DAY);
  return days === 1 ? "yesterday" : `${days} days ago`;
}

export function formatCount(n: number, noun: string): string {
  return `${n.toLocaleString()} ${noun}${n === 1 ? "" : "s"}`;
}
