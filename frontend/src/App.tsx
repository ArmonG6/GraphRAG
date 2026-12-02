import {
  useCallback, useEffect, useMemo, useRef, useState,
  type FormEvent, type KeyboardEvent, type UIEvent, type WheelEvent,
} from "react";
import { askQuestion } from "./api/client";
import { chatSelection, loadChats, newChat, newId, saveChats, type Chat, type ChatMessage } from "./api/chats";
import {
  STAGES,
  advanceIngestion,
  elapsed,
  formatCount,
  ingestionPercent,
  loadRepos,
  newRepo,
  retryIngestion,
  saveRepos,
  suggestionsFor,
  timeAgo,
  type Repo,
  type RepoStatus,
} from "./api/repos";
import {
  fetchJobs,
  fetchSources,
  has,
  jobFor,
  startIngest,
  isEmpty,
  loadSelection,
  saveSelection,
  selectionKey,
  selectionNames,
  setSourceSelected,
  toChatSelection,
  toggle,
  type IngestJob,
  type Selection,
  type Source,
} from "./api/sources";
import type { ChatTurn, Citation, ProgressStep, ToolCall } from "./api/types";
import type { Session } from "./api/session";
import Account from "./Account";
import AddRepoDialog from "./AddRepoDialog";
import AssistantMessage, { LiveAnswer } from "./AssistantMessage";
import Icon from "./Icon";
import IngestionProgress from "./IngestionProgress";
import { LiveProgress } from "./Progress";
import ProjectsPanel from "./ProjectsPanel";
import RepoPicker, { type PickSource } from "./RepoPicker";
import Sidebar from "./Sidebar";

// Narrower than this, the chat history opens over the chat instead of beside it.
const WIDE_SCREEN = "(min-width: 900px)";

// How long a message at the bottom ("Chat deleted · Undo") stays up.
const TOAST_MS = 6000;

// How often the simulated ingestion moves on.
const INGESTION_TICK_MS = 250;

// How often a running ingestion is asked how it is doing.
const JOB_POLL_MS = 2000;

// The sources list is retried a few times before giving up on the backend: see the effect.
const SOURCES_RETRIES = 4;
const SOURCES_RETRY_MS = 3000;

/** One line of an error, short enough for a picker row. */
function short(text: string, limit = 90): string {
  const line = text.replace(/\s+/g, " ").trim();
  return line.length > limit ? `${line.slice(0, limit - 1)}…` : line;
}

// What the backend has done so far for a question, and what it is doing now (null: nothing left),
// then the answer's text as the model writes it, with the tags it may cite, and how a follow-up was read.
// lookups and routeReason: what the steps looked up and why, shown under the steps while the answer streams in.
type Progress = {
  steps: ProgressStep[];
  next: string | null;
  text: string;
  citations: Record<string, Citation>;
  understoodAs: string | null;
  lookups: ToolCall[];
  routeReason: string | null;
};

// Scrolling back down to within this many pixels of the bottom follows new text again.
const STICK_PX = 40;

// A short message above the composer, with one action.
type Toast =
  | { kind: "deleted"; chatId: string; wasOpen: boolean } // Undo restores the chat, and reopens it if it was open
  | { kind: "ready"; repo: string } // a source finished ingesting: switch to it
  | { kind: "failed"; text: string }; // an ingestion stopped: say why

function isWideScreen() {
  return window.matchMedia?.(WIDE_SCREEN).matches ?? true;
}

function toHistory(messages: ChatMessage[]): ChatTurn[] {
  return messages.flatMap((m): ChatTurn[] =>
    m.role === "user"
      ? [{ role: "user", content: m.text }]
      : m.role === "assistant"
        ? [{ role: "assistant", content: m.response.answer }]
        : [],
  );
}

export default function App({ session, onSignOut }: { session: Session; onSignOut: () => void }) {
  const [chats, setChats] = useState<Chat[]>(loadChats);
  // null: a new chat, saved to the history when its first question is sent.
  const [activeId, setActiveId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  // Chats waiting for an answer. An answer lands in its own chat, even if another chat is open by then.
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set());
  // Live progress per pending chat, keyed like `pending`.
  const [progress, setProgress] = useState<ReadonlyMap<string, Progress>>(new Map());
  // The newest answer, which types itself out; answers reopened from the history show at once.
  const [freshId, setFreshId] = useState<string | null>(null);
  // How much of the newest answer was already shown while it streamed in (in words and spaces).
  const [freshStart, setFreshStart] = useState(0);
  const liveShown = useRef(new Map<string, number>());
  // Whether "How this answer was found" was open as the answer finished streaming, so it stays open.
  const [freshStepsOpen, setFreshStepsOpen] = useState(false);
  const liveStepsOpen = useRef(new Map<string, boolean>());
  const [sidebarOpen, setSidebarOpen] = useState(isWideScreen);
  const [toast, setToast] = useState<Toast | null>(null);
  // The demo repositories: they carry the simulated ingestion, which the registry has no
  // equivalent for (real ingestion is a command run outside the app).
  const [repos, setRepos] = useState(loadRepos);
  // The sources in public.sources. null until the backend answers, and stays null when it has
  // no registry (no Postgres, or the API is down): the demo data then stands in for it.
  const [registry, setRegistry] = useState<Source[] | null>(null);
  // Whether the registry has answered yet. While it is loading, no demo data is shown: a
  // page that flashes made-up repositories is worse than one that says it is loading.
  const [registryState, setRegistryState] = useState<"loading" | "ready" | "missing">("loading");
  // Ingestion runs started from this browser. They live in the API process, so they are polled.
  const [jobs, setJobs] = useState<IngestJob[]>([]);
  // What new questions are about. Empty means every source.
  const [selection, setSelection] = useState<Selection>(loadSelection);
  const [addingRepo, setAddingRepo] = useState(false);
  // The projects workspace screen (a separate, self-contained panel).
  const [projectsOpen, setProjectsOpen] = useState(false);
  // The repository whose ingestion card is showing, if any.
  const [progressFor, setProgressFor] = useState<string | null>(null);
  const lastStatus = useRef(new Map<string, RepoStatus>(repos.map((r) => [r.fullName, r.status])));
  const bottomRef = useRef<HTMLDivElement>(null);
  // Follow new text only while the reader is at the bottom; scrolling up stops it until they come back.
  const stickToBottom = useRef(true);
  const lastScrollTop = useRef(0);

  const active = chats.find((chat) => chat.id === activeId && !chat.deletedAt) ?? null;
  const messages = active?.messages ?? [];
  const loading = active !== null && pending.has(active.id);
  const activeProgress = active ? progress.get(active.id) : undefined;

  useEffect(() => {
    saveChats(chats);
  }, [chats]);

  useEffect(() => {
    saveSelection(selection);
  }, [selection]);

  // What the picker lists: the real registry when the backend has one, the demo repositories
  // otherwise. The demo rows also carry the simulated ingestion the registry has no equivalent for.
  const pickSources = useMemo<PickSource[]>(() => {
    if (registryState === "loading") return [];
    if (registry) {
      return registry.map((source) => {
        const job = jobFor(jobs, source.id);
        const running = job?.status === "running" || job?.status === "queued";
        const failed = job?.status === "failed";
        // What the row says about ingestion: the run in this browser first, then what the
        // database recorded from an earlier one.
        const meta = running
          ? `ingesting now… (${elapsed(job!.started_at)})`
          : failed
            ? `failed: ${short(job!.error ?? "unknown error")}`
            : source.last_error
              ? `failed: ${short(source.last_error)}`
              : source.last_synced_at
                ? `synced ${timeAgo(source.last_synced_at)}`
                : "not ingested yet — click to ingest";
        return {
          kind: source.kind,
          externalId: source.external_id,
          title: source.kind === "jira" ? source.project_key ?? source.external_id : source.external_id.split("/")[1] ?? source.external_id,
          subtitle: source.kind === "jira" ? source.site ?? "" : source.external_id.split("/")[0] ?? "",
          status: running ? ("ingesting" as const) : failed ? ("failed" as const) : ("ready" as const),
          meta,
        };
      });
    }
    return repos.map((repo) => ({
      kind: "github" as const,
      demo: true,
      externalId: repo.fullName,
      title: repo.fullName.split("/")[1] ?? repo.fullName,
      subtitle: repo.fullName.split("/")[0] ?? "",
      status: repo.status,
      percent: repo.status === "ingesting" ? ingestionPercent(repo) : undefined,
      stage: repo.ingestion ? STAGES[repo.ingestion.stage]?.label : undefined,
      meta: [
        repo.language,
        formatCount(repo.commits, "commit"),
        formatCount(repo.pullRequests, "PR"),
        repo.lastSyncedAt ? `synced ${timeAgo(repo.lastSyncedAt)}` : null,
      ]
        .filter(Boolean)
        .join(" · "),
    }));
  }, [registry, registryState, repos, jobs]);

  // The real list of sources, once. Without one, the demo repositories are all the app knows.
  const refreshSources = useCallback(
    async (signal?: AbortSignal, initial = false) => {
      const response = await fetchSources(signal);
      if (!response?.available) return false;
      setRegistryState("ready");
      setRegistry(response.sources);
      if (!initial) return true;
      // The registry's own selection is the default: it is what `run.py --all` ingests too.
      const chosen = response.sources.filter((s) => s.selected);
      if (chosen.length > 0) {
        setSelection({
          repos: chosen.filter((s) => s.kind === "github").map((s) => s.external_id),
          jiraProjects: chosen.filter((s) => s.kind === "jira").map((s) => s.external_id),
        });
      }
      return true;
    },
    [],
  );

  // Loaded once, with a few retries: the API is often started next to the UI, and a page
  // that loaded a second early would otherwise sit on the demo data for good.
  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    async function load(attempt: number) {
      const ok = await refreshSources(controller.signal, true).catch(() => false);
      if (cancelled) return;
      if (ok) return;
      if (attempt < SOURCES_RETRIES) {
        setTimeout(() => void load(attempt + 1), SOURCES_RETRY_MS);
      } else {
        setRegistryState("missing"); // no backend: the demo repositories stand in for it
      }
    }
    void load(0);
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [refreshSources]);

  // Ingestion runs live in the API process: ask how they are doing while any is running.
  const jobsRunning = jobs.some((job) => job.status === "running" || job.status === "queued");
  const seenJobs = useRef(new Map<number, string>());
  useEffect(() => {
    if (!registry || !jobsRunning) return;
    const controller = new AbortController();
    const timer = setInterval(() => {
      fetchJobs(controller.signal)
        .then((latest) => {
          if (latest) setJobs(latest);
        })
        .catch(() => {
          // The next poll will try again.
        });
    }, JOB_POLL_MS);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [registry, jobsRunning]);

  // A run that has just finished: say so, and bring the list up to date (it holds the sync time).
  useEffect(() => {
    for (const job of jobs) {
      if (seenJobs.current.get(job.source_id) === job.status) continue;
      seenJobs.current.set(job.source_id, job.status);
      if (job.status === "succeeded") {
        setToast({ kind: "ready", repo: job.target });
        void refreshSources();
      } else if (job.status === "failed") {
        setToast({ kind: "failed", text: `${job.target} could not be ingested: ${short(job.error ?? "unknown error", 120)}` });
        void refreshSources();
      }
    }
  }, [jobs, refreshSources]);

  useEffect(() => {
    saveRepos(repos);
  }, [repos]);

  // The simulated ingestion: runs while any repository is ingesting.
  const ingesting = repos.some((r) => r.status === "ingesting");
  useEffect(() => {
    if (!ingesting) return;
    const timer = setInterval(
      () => setRepos((prev) => prev.map((r) => advanceIngestion(r, INGESTION_TICK_MS))),
      INGESTION_TICK_MS,
    );
    return () => clearInterval(timer);
  }, [ingesting]);

  // A repository that just finished says so, unless its card is already showing that.
  useEffect(() => {
    for (const repo of repos) {
      const finished = lastStatus.current.get(repo.fullName) === "ingesting" && repo.status === "ready";
      if (finished && repo.fullName !== progressFor) setToast({ kind: "ready", repo: repo.fullName });
    }
    lastStatus.current = new Map(repos.map((r) => [r.fullName, r.status]));
  }, [repos, progressFor]);

  // Called as answers and steps arrive and while an answer types out. Instant, not smooth:
  // a smooth scroll still moving would read as the reader scrolling away.
  const followBottom = useCallback(() => {
    if (stickToBottom.current) bottomRef.current?.scrollIntoView({ block: "end" });
  }, []);

  useEffect(followBottom, [
    followBottom,
    activeId,
    messages.length,
    loading,
    activeProgress?.steps.length,
    activeProgress?.text.length,
  ]);

  // The app only ever scrolls down, so any move up is the reader: stop following at once.
  // (A wheel or trackpad moves a few pixels at a time; waiting until they are far from the
  // bottom let the next word pull them back.)
  const rememberShown = useCallback(
    (tokens: number) => {
      if (activeId) liveShown.current.set(activeId, tokens);
    },
    [activeId],
  );
  const rememberStepsOpen = useCallback(
    (open: boolean) => {
      if (activeId) liveStepsOpen.current.set(activeId, open);
    },
    [activeId],
  );

  function onMessagesScroll(e: UIEvent<HTMLDivElement>) {
    const el = e.currentTarget;
    const fromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    // Moved up but still exactly at the bottom: the page got shorter (the steps gave way to the
    // answer) and the browser moved up with it, not the reader.
    if (el.scrollTop < lastScrollTop.current - 1 && fromBottom > 1) stickToBottom.current = false;
    else if (fromBottom < STICK_PX) stickToBottom.current = true;
    lastScrollTop.current = el.scrollTop;
  }

  // A wheel or swipe up stops following even before the page moves, e.g. mid-word.
  function stopFollowing(e: WheelEvent<HTMLDivElement>) {
    if (e.deltaY < 0) stickToBottom.current = false;
  }

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(null), TOAST_MS);
    return () => clearTimeout(timer);
  }, [toast]);

  function addMessage(chatId: string, message: ChatMessage) {
    const at = new Date().toISOString();
    setChats((prev) =>
      prev.map((chat) => (chat.id === chatId ? { ...chat, messages: [...chat.messages, message], updatedAt: at } : chat)),
    );
  }

  async function send(question: string) {
    question = question.trim();
    if (!question || loading) return;

    const history = toHistory(messages);
    let chatId = active?.id;
    // A chat keeps the sources it was started on, so an answer always covers the same ones.
    const asked = active ? chatSelection(active) : selection;
    const repo = asked.repos[0] ?? null;
    if (!chatId) {
      const chat = newChat(question, repo, asked);
      chatId = chat.id;
      setChats((prev) => [chat, ...prev]);
      setActiveId(chat.id);
    }
    const id = chatId;

    stickToBottom.current = true; // asking a question brings the reader back to the newest messages
    addMessage(id, { id: newId(), role: "user", text: question });
    setInput("");
    setPending((prev) => new Set(prev).add(id));
    const live: Progress = {
      steps: [],
      next: "Understanding your question",
      text: "",
      citations: {},
      understoodAs: null,
      lookups: [],
      routeReason: null,
    };
    const showProgress = () =>
      setProgress((prev) => new Map(prev).set(id, { ...live, steps: [...live.steps], lookups: [...live.lookups] }));
    showProgress();
    try {
      const response = await askQuestion(
        { question, history, selection: toChatSelection(asked) },
        undefined,
        (event) => {
          if (event.type === "step") {
            const { step, label, detail, seconds } = event;
            live.steps.push({ step, label, detail, seconds });
            live.next = event.next;
            live.lookups.push(...(event.lookups ?? []));
            if (event.reason) live.routeReason = event.reason;
          } else if (event.type === "start") {
            live.next = event.next;
          } else if (event.type === "citations") {
            live.citations = event.citations;
          } else if (event.type === "understood") {
            live.understoodAs = event.question;
          } else if (event.type === "token") {
            live.text += event.text;
          }
          showProgress();
        },
      );
      const message: ChatMessage = { id: newId(), role: "assistant", response, steps: live.steps };
      addMessage(id, message);
      // The answer carries on typing from where the streamed draft got to (from the start
      // when nothing streamed: a backend without streaming, or a standard reply).
      setFreshStart(live.text ? (liveShown.current.get(id) ?? 0) : 0);
      setFreshStepsOpen(live.text ? (liveStepsOpen.current.get(id) ?? false) : false);
      setFreshId(message.id);
    } catch (err) {
      const text = err instanceof Error ? err.message : String(err);
      addMessage(id, { id: newId(), role: "error", text });
    } finally {
      setPending((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
      setProgress((prev) => {
        const next = new Map(prev);
        next.delete(id);
        return next;
      });
      liveShown.current.delete(id);
      liveStepsOpen.current.delete(id);
    }
  }

  function changeChat(id: string, change: (chat: Chat) => Partial<Chat>) {
    setChats((prev) => prev.map((chat) => (chat.id === id ? { ...chat, ...change(chat) } : chat)));
  }

  // Pinning doesn't count as activity: the chat keeps its place by date when unpinned.
  function togglePin(id: string) {
    changeChat(id, (chat) => ({ pinned: !chat.pinned }));
  }

  // Soft delete: the chat is only marked deleted, and can be restored until it expires.
  function deleteChat(id: string) {
    changeChat(id, () => ({ deletedAt: new Date().toISOString() }));
    const wasOpen = id === activeId;
    if (wasOpen) setActiveId(null);
    setToast({ kind: "deleted", chatId: id, wasOpen });
  }

  function clearDeletedToast(chatId: string) {
    setToast((current) => (current?.kind === "deleted" && current.chatId === chatId ? null : current));
  }

  function restoreChat(id: string) {
    changeChat(id, () => ({ deletedAt: null }));
    clearDeletedToast(id);
  }

  function deleteForever(id: string) {
    setChats((prev) => prev.filter((chat) => chat.id !== id));
    clearDeletedToast(id);
  }

  function onToastAction() {
    if (toast?.kind === "deleted") {
      restoreChat(toast.chatId);
      if (toast.wasOpen) setActiveId(toast.chatId);
    } else if (toast?.kind === "ready") {
      // A Jira target is "<site>/<KEY>", a repository "owner/name": the registry knows which.
      const isJira = registry?.some((s) => s.kind === "jira" && s.external_id === toast.repo) ?? false;
      chooseSelection(
        isJira ? { repos: [], jiraProjects: [toast.repo] } : { repos: [toast.repo], jiraProjects: [] },
      );
    }
    setToast(null);
  }

  // A repository added while the backend has no registry: the demo data stands in for it.
  function addRepo(fullName: string) {
    setRepos((prev) => [...prev, newRepo(fullName)]);
    setAddingRepo(false);
    setProgressFor(fullName);
  }

  // A source the backend registered. Adding one means wanting it: select it and fill it.
  function addSource(source: Source) {
    setRegistry((prev) => [...(prev ?? []), source]);
    setAddingRepo(false);
    chooseSelection(
      source.kind === "jira"
        ? { repos: selection.repos, jiraProjects: [...selection.jiraProjects, source.external_id] }
        : { repos: [...selection.repos, source.external_id], jiraProjects: selection.jiraProjects },
    );
    void ingestSource(source.id, source.external_id);
  }

  /** Start filling the database for one source, and say what happened if it cannot start. */
  async function ingestSource(id: number, target: string) {
    const result = await startIngest(id);
    if ("error" in result) {
      setToast({ kind: "failed", text: `${target}: ${result.error}` });
      return;
    }
    setJobs((prev) => [result.job, ...prev.filter((job) => job.source_id !== id)]);
  }

  function retryRepo(fullName: string) {
    setRepos((prev) => prev.map((r) => (r.fullName === fullName ? retryIngestion(r) : r)));
  }

  function askAboutRepo(fullName: string) {
    chooseSelection({ repos: [fullName], jiraProjects: [] });
    setProgressFor(null);
  }

  function closeSidebarOnNarrowScreen() {
    if (!isWideScreen()) setSidebarOpen(false);
  }

  function startNewChat() {
    stickToBottom.current = true;
    setActiveId(null);
    setInput("");
    closeSidebarOnNarrowScreen();
  }

  function openChat(id: string) {
    stickToBottom.current = true;
    setActiveId(id);
    const chat = chats.find((c) => c.id === id);
    if (chat) setSelection(chatSelection(chat));
    closeSidebarOnNarrowScreen();
  }

  // Questions in a chat are about its sources, so picking another set starts a new chat.
  function chooseSelection(next: Selection) {
    setSelection(next);
    if (active && selectionKey(chatSelection(active)) !== selectionKey(next)) setActiveId(null);
  }

  function toggleSource(kind: "github" | "jira", externalId: string) {
    // With a registry, a source that holds nothing yet has nothing to be selected for: an
    // ingestion is what it needs. The demo rows keep their simulated progress card.
    const registered = registry?.find((s) => s.kind === kind && s.external_id === externalId);
    if (registry && registered) {
      const job = jobFor(jobs, registered.id);
      if (job?.status === "running" || job?.status === "queued") return; // the row already says so
      if (!registered.last_synced_at || registered.last_error || job?.status === "failed") {
        void ingestSource(registered.id, externalId);
        return;
      }
    }
    const source = pickSources.find((s) => s.kind === kind && s.externalId === externalId);
    if (!registry && source?.status && source.status !== "ready") {
      setProgressFor(externalId); // the demo's ingesting or failed repository
      return;
    }
    const next = toggle(selection, kind, externalId);
    chooseSelection(next);
    // Keep the registry's own selection in step: it is what `run.py --all` ingests.
    if (registered) {
      const checked = has(next, kind, externalId);
      setRegistry((prev) => prev?.map((s) => (s.id === registered.id ? { ...s, selected: checked } : s)) ?? null);
      void setSourceSelected(registered.id, checked);
    }
  }

  function emptyRepoLine() {
    if (isEmpty(selection)) {
      const ready = pickSources.filter((s) => (s.status ?? "ready") === "ready").length;
      return <>Asking about all {ready} ready sources</>;
    }
    const names = selectionNames(selection, registry ?? []);
    if (isEmpty({ repos: [], jiraProjects: [] }) || names.length === 0) {
      // Demo data: the repository's counts live in api/repos.ts, not in the registry.
      const repo = repos.find((r) => selection.repos.length === 1 && r.fullName === selection.repos[0]);
      if (repo) {
        return (
          <>
            Asking about <b>{repo.fullName}</b>: {formatCount(repo.commits, "commit")},{" "}
            {formatCount(repo.pullRequests, "pull request")}, {formatCount(repo.components, "component")}
          </>
        );
      }
      return (
        <>
          Asking about <b>{[...selection.repos, ...selection.jiraProjects].join(", ")}</b>
        </>
      );
    }
    return (
      <>
        Asking about <b>{names.join(", ")}</b>
      </>
    );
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

  const progressRepo = repos.find((r) => r.fullName === progressFor);

  return (
    <div className={`app${sidebarOpen ? " sidebar-open" : ""}`}>
      {sidebarOpen && (
        <>
          <Sidebar
            chats={chats}
            activeId={active?.id ?? null}
            onSelect={openChat}
            onNewChat={startNewChat}
            onTogglePin={togglePin}
            onDelete={deleteChat}
            onRestore={restoreChat}
            onDeleteForever={deleteForever}
            onClose={() => setSidebarOpen(false)}
          />
          <div className="sidebar-backdrop" onClick={() => setSidebarOpen(false)} aria-hidden />
        </>
      )}

      <div className="main">
        <header className="header">
          <button
            className="icon-button"
            onClick={() => setSidebarOpen((open) => !open)}
            aria-label={sidebarOpen ? "Hide chat history" : "Show chat history"}
            aria-expanded={sidebarOpen}
            title={sidebarOpen ? "Hide chat history" : "Show chat history"}
          >
            <Icon name="sidebar" />
          </button>
          <div className="logo">CGI</div>
          <div className="header-title">
            <h1>Contribution Intelligence</h1>
            <p className="subtitle">Ask who works on what, who knows what, and what changed.</p>
          </div>
          <RepoPicker
            sources={pickSources}
            loading={registryState === "loading"}
            selection={selection}
            onToggle={toggleSource}
            onClear={() => chooseSelection({ repos: [], jiraProjects: [] })}
            onAdd={() => setAddingRepo(true)}
            onShowProgress={setProgressFor}
          />
          <button
            className="icon-button"
            onClick={() => setProjectsOpen(true)}
            aria-label="Projects"
            title="Projects: workspaces of repositories and Jira boards"
          >
            <Icon name="projects" />
          </button>
          {!sidebarOpen && (
            <button className="new-chat" onClick={startNewChat} disabled={!active}>
              <span aria-hidden>+</span> New chat
            </button>
          )}
          <Account session={session} onSignOut={onSignOut} />
        </header>

        <div className="messages" onScroll={onMessagesScroll} onWheel={stopFollowing}>
          <div className="messages-inner">
            {messages.length === 0 && !loading && (
              <div className="empty">
                <h2>What do you want to know?</h2>
                <p>Every answer links back to the commits, PRs and people behind it.</p>
                <p className="empty-repo">
                  <Icon name={isEmpty(selection) ? "layers" : "repo"} />
                  {emptyRepoLine()}
                </p>
                <div className="suggestions">
                  {suggestionsFor(selection.repos.length === 1 ? selection.repos[0] : null).map((s) => (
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
                <AssistantMessage
                  key={m.id}
                  response={m.response}
                  steps={m.steps ?? []}
                  animate={m.id === freshId}
                  startAt={m.id === freshId ? freshStart : 0}
                  stepsOpen={m.id === freshId && freshStepsOpen}
                  onGrow={followBottom}
                />
              ),
            )}

            {loading && activeProgress?.text ? (
              <LiveAnswer
                key={active?.id}
                text={activeProgress.text}
                citations={activeProgress.citations}
                understoodAs={activeProgress.understoodAs}
                steps={activeProgress.steps}
                lookups={activeProgress.lookups}
                routeReason={activeProgress.routeReason}
                onStepsOpen={rememberStepsOpen}
                onShown={rememberShown}
                onGrow={followBottom}
              />
            ) : loading && (
              <div className="message assistant">
                <div className="bubble">
                  {activeProgress ? (
                    <LiveProgress steps={activeProgress.steps} next={activeProgress.next} />
                  ) : (
                    <span className="typing" aria-label="Thinking">
                      <span />
                      <span />
                      <span />
                    </span>
                  )}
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

      {toast && (
        <div className="toast" role="status">
          <span>
            {toast.kind === "deleted"
              ? "Chat deleted"
              : toast.kind === "failed"
                ? toast.text
                : `${toast.repo} is ready`}
          </span>
          <button onClick={onToastAction}>
            {toast.kind === "deleted" ? "Undo" : toast.kind === "failed" ? "Dismiss" : "Ask about it"}
          </button>
        </div>
      )}

      {projectsOpen && <ProjectsPanel session={session} onClose={() => setProjectsOpen(false)} />}

      {addingRepo && (
        <AddRepoDialog
          existing={repos.map((r) => r.fullName)}
          registry={registry !== null}
          onAdd={addRepo}
          onAdded={addSource}
          onClose={() => setAddingRepo(false)}
        />
      )}

      {progressRepo && (
        <IngestionProgress
          repo={progressRepo}
          onClose={() => setProgressFor(null)}
          onRetry={retryRepo}
          onUse={askAboutRepo}
        />
      )}
    </div>
  );
}
