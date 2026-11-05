// The repositories the app can answer about, and their ingestion. Mock data, kept in this
// browser, until the backend lists repositories and runs ingestion itself.
// presmihaylov/todocheck's description, language and counts are real (from the team's
// Postgres and graph); its sync time and the acme/* repositories are made up, and
// ingestion is simulated on a timer (advanceIngestion).

export type RepoStatus = "ready" | "ingesting" | "failed";

export interface Ingestion {
  /** Index into STAGES of the stage running (or that failed). */
  stage: number;
  /** Items finished in that stage; fractional while simulated. */
  done: number;
  /** ISO time the ingestion started. */
  startedAt: string;
  /** Why it stopped, when status is "failed". */
  error: string | null;
}

export interface Repo {
  /** "owner/name", the same form as the backend's repo filter. */
  fullName: string;
  description: string;
  language: string | null;
  commits: number;
  pullRequests: number;
  /** Top-level folders, plus "(root)" for top-level files. */
  components: number;
  /** ISO time the last ingestion finished; null if none has. */
  lastSyncedAt: string | null;
  status: RepoStatus;
  /** Set while ingesting, or after a failed ingestion. */
  ingestion: Ingestion | null;
}

/** The ingestion pipeline, in order: the same steps as backend/ingestion and the setup guide. */
export const STAGES = [
  { label: "Fetch from GitHub", about: "Commits, pull requests, reviews and comments", unit: "commit", verb: "fetched", ms: 5000 },
  { label: "Summarize each commit", about: "An LLM summary and category per commit", unit: "commit", verb: "summarized", ms: 9000 },
  { label: "Embed the summaries", about: "So questions can find commits by meaning", unit: "commit", verb: "embedded", ms: 4000 },
  { label: "Load the graph", about: "People, commits, files and pull requests into Neo4j", unit: "commit", verb: "loaded", ms: 3000 },
  { label: "Score expertise", about: "Who knows each component", unit: "component", verb: "scored", ms: 2000 },
] as const;

const REPOS_KEY = "contribution-intelligence.repos.v1";
const SELECTED_KEY = "contribution-intelligence.repo.v1";
const MINUTE = 60 * 1000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const TOTAL_MS = STAGES.reduce((sum, stage) => sum + stage.ms, 0);

function defaultRepos(now = Date.now()): Repo[] {
  const ago = (ms: number) => new Date(now - ms).toISOString();
  const ready = { status: "ready", ingestion: null } as const;
  return [
    {
      fullName: "presmihaylov/todocheck",
      description: "A static code analyser for annotated TODO comments",
      language: "Go",
      commits: 184,
      pullRequests: 141,
      components: 19,
      lastSyncedAt: ago(2 * DAY),
      ...ready,
    },
    {
      fullName: "acme/payments",
      description: "Charges, retries and billing for the payments platform",
      language: "Python",
      commits: 1248,
      pullRequests: 312,
      components: 14,
      lastSyncedAt: ago(5 * HOUR),
      ...ready,
    },
    {
      fullName: "acme/web-dashboard",
      description: "Customer dashboard for payments and reports",
      language: "TypeScript",
      commits: 863,
      pullRequests: 205,
      components: 11,
      lastSyncedAt: ago(DAY + 3 * HOUR),
      ...ready,
    },
    {
      fullName: "acme/mobile-app",
      description: "The iOS and Android app",
      language: "Kotlin",
      commits: 540,
      pullRequests: 97,
      components: 9,
      lastSyncedAt: ago(9 * DAY),
      ...ready,
    },
    // Shows what a failed ingestion looks like.
    {
      fullName: "acme/data-pipeline",
      description: "Nightly exports and reporting jobs",
      language: "Python",
      commits: 731,
      pullRequests: 188,
      components: 12,
      lastSyncedAt: null,
      status: "failed",
      ingestion: {
        stage: 1,
        done: 212,
        startedAt: ago(40 * MINUTE),
        error: "The LLM provider's rate limit was reached (HTTP 429). Wait a few minutes, then retry.",
      },
    },
  ];
}

export function loadRepos(): Repo[] {
  try {
    const raw = localStorage.getItem(REPOS_KEY);
    if (raw !== null) {
      const repos: unknown = JSON.parse(raw);
      if (Array.isArray(repos)) return repos as Repo[];
    }
  } catch {
    // Storage blocked, or the saved data can't be read: start from the defaults.
  }
  return defaultRepos();
}

export function saveRepos(repos: Repo[]): void {
  try {
    localStorage.setItem(REPOS_KEY, JSON.stringify(repos));
  } catch {
    // Storage full or blocked: the list lasts until the page is reloaded.
  }
}

/** "owner/name" from "owner/name" or a GitHub link, or why the text isn't one. */
export function parseRepoInput(text: string): { fullName: string } | { error: string } {
  const value = text.trim();
  if (!value) return { error: "Enter a repository." };
  // A link may go deeper ("/tree/main", "?tab=readme") or end in ".git"; only owner and name are kept.
  const match =
    value.match(/^(?:https?:\/\/)?(?:www\.)?github\.com\/([\w.-]+)\/([\w.-]+?)(?:\.git)?(?:[/?#].*)?$/i) ??
    value.match(/^([\w.-]+)\/([\w.-]+?)(?:\.git)?$/);
  if (!match) return { error: "Use owner/name or a GitHub link, like presmihaylov/todocheck." };
  return { fullName: `${match[1]}/${match[2]}` };
}

/** A repository just added, starting its ingestion. Its counts are made up until a real ingestion fills them. */
export function newRepo(fullName: string, now = Date.now()): Repo {
  const commits = 120 + Math.floor(Math.random() * 600);
  return {
    fullName,
    description: "",
    language: null,
    commits,
    pullRequests: Math.round(commits * (0.2 + Math.random() * 0.2)),
    components: 6 + Math.floor(Math.random() * 12),
    lastSyncedAt: null,
    status: "ingesting",
    ingestion: { stage: 0, done: 0, startedAt: new Date(now).toISOString(), error: null },
  };
}

/** How many items a stage works through: commits, or components when scoring. */
export function stageTotal(repo: Repo, stage: number): number {
  return STAGES[stage]?.unit === "component" ? repo.components : repo.commits;
}

/** Overall progress, 0-100, with each stage weighted by how long it takes. */
export function ingestionPercent(repo: Repo): number {
  if (repo.status === "ready" || !repo.ingestion) return 100;
  const { stage, done } = repo.ingestion;
  const finished = STAGES.slice(0, stage).reduce((sum, s) => sum + s.ms, 0);
  const current = (STAGES[stage]?.ms ?? 0) * Math.min(1, done / Math.max(1, stageTotal(repo, stage)));
  return Math.min(99, Math.floor(((finished + current) / TOTAL_MS) * 100));
}

/** The simulation: moves an ingesting repository on by `ms` of work. */
export function advanceIngestion(repo: Repo, ms: number, now = Date.now()): Repo {
  const ingestion = repo.ingestion;
  if (repo.status !== "ingesting" || !ingestion) return repo;
  const total = stageTotal(repo, ingestion.stage);
  const done = ingestion.done + (total * ms) / STAGES[ingestion.stage].ms;
  if (done < total) return { ...repo, ingestion: { ...ingestion, done } };
  if (ingestion.stage + 1 < STAGES.length) return { ...repo, ingestion: { ...ingestion, stage: ingestion.stage + 1, done: 0 } };
  return { ...repo, status: "ready", ingestion: null, lastSyncedAt: new Date(now).toISOString() };
}

/** Starts a failed ingestion again from the stage that failed. */
export function retryIngestion(repo: Repo): Repo {
  if (repo.status !== "failed" || !repo.ingestion) return repo;
  return { ...repo, status: "ingesting", ingestion: { ...repo.ingestion, error: null } };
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

const GENERAL_SUGGESTIONS = ["Who are the main contributors?", "Who reviews the most pull requests?", "What changed recently?"];
const ALL_REPOS_SUGGESTIONS = ["What has Preslav worked on?", "Who is the expert on billing?", "Which PR added retries?"];

/** Example questions for a repository, or for all of them (null). */
export function suggestionsFor(repo: string | null): string[] {
  if (!repo) return ALL_REPOS_SUGGESTIONS;
  return SUGGESTIONS[repo] ?? GENERAL_SUGGESTIONS;
}

/** The repository picked last time: null for all repositories. */
export function loadSelectedRepo(): string | null {
  try {
    const saved = localStorage.getItem(SELECTED_KEY);
    if (saved) return saved === "all" ? null : saved;
  } catch {
    // Storage blocked: fall through to the default.
  }
  return defaultRepos()[0].fullName;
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

/** "0:42", "12:05": time since an ISO moment. */
export function elapsed(iso: string, now = Date.now()): string {
  const seconds = Math.max(0, Math.floor((now - Date.parse(iso)) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export function formatCount(n: number, noun: string): string {
  return `${Math.floor(n).toLocaleString()} ${noun}${Math.floor(n) === 1 ? "" : "s"}`;
}
