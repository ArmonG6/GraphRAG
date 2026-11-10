import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent, type UIEvent, type WheelEvent } from "react";
import { askQuestion } from "./api/client";
import { loadChats, newChat, newId, saveChats, type Chat, type ChatMessage } from "./api/chats";
import {
  advanceIngestion,
  formatCount,
  loadRepos,
  loadSelectedRepo,
  newRepo,
  retryIngestion,
  saveRepos,
  saveSelectedRepo,
  suggestionsFor,
  type RepoStatus,
} from "./api/repos";
import type { ChatTurn, Citation, ProgressStep, ToolCall } from "./api/types";
import type { Session } from "./api/session";
import Account from "./Account";
import AddRepoDialog from "./AddRepoDialog";
import AssistantMessage, { LiveAnswer } from "./AssistantMessage";
import Icon from "./Icon";
import IngestionProgress from "./IngestionProgress";
import { LiveProgress } from "./Progress";
import RepoPicker from "./RepoPicker";
import Sidebar from "./Sidebar";

// Narrower than this, the chat history opens over the chat instead of beside it.
const WIDE_SCREEN = "(min-width: 900px)";

// How long a message at the bottom ("Chat deleted · Undo") stays up.
const TOAST_MS = 6000;

// How often the simulated ingestion moves on.
const INGESTION_TICK_MS = 250;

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
  | { kind: "ready"; repo: string }; // a repository finished ingesting: switch to it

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
  const [repos, setRepos] = useState(loadRepos);
  // The repository new questions are about: null for all of them.
  const [selectedRepo, setSelectedRepo] = useState<string | null>(loadSelectedRepo);
  const [addingRepo, setAddingRepo] = useState(false);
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
    saveSelectedRepo(selectedRepo);
  }, [selectedRepo]);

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
    // A chat keeps the repository it was started on.
    const repo = active ? (active.repo ?? selectedRepo) : selectedRepo;
    if (!chatId) {
      const chat = newChat(question, selectedRepo);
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
      const response = await askQuestion({ question, history, repo }, undefined, (event) => {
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
      });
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
      chooseRepo(toast.repo);
    }
    setToast(null);
  }

  function addRepo(fullName: string) {
    setRepos((prev) => [...prev, newRepo(fullName)]);
    setAddingRepo(false);
    setProgressFor(fullName);
  }

  function retryRepo(fullName: string) {
    setRepos((prev) => prev.map((r) => (r.fullName === fullName ? retryIngestion(r) : r)));
  }

  function askAboutRepo(fullName: string) {
    chooseRepo(fullName);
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
    const repo = chats.find((chat) => chat.id === id)?.repo;
    if (repo !== undefined) setSelectedRepo(repo);
    closeSidebarOnNarrowScreen();
  }

  // Questions in a chat are about its repository, so picking another one starts a new chat.
  function chooseRepo(repo: string | null) {
    setSelectedRepo(repo);
    if (active && (active.repo ?? null) !== repo) setActiveId(null);
  }

  function emptyRepoLine() {
    const repo = repos.find((r) => r.fullName === selectedRepo);
    if (!repo) return <>Asking about all {repos.filter((r) => r.status === "ready").length} ready repositories</>;
    return (
      <>
        Asking about <b>{repo.fullName}</b>: {formatCount(repo.commits, "commit")},{" "}
        {formatCount(repo.pullRequests, "pull request")}, {formatCount(repo.components, "component")}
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
            repos={repos}
            selected={selectedRepo}
            onSelect={chooseRepo}
            onAdd={() => setAddingRepo(true)}
            onShowProgress={setProgressFor}
          />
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
                  <Icon name={selectedRepo ? "repo" : "layers"} />
                  {emptyRepoLine()}
                </p>
                <div className="suggestions">
                  {suggestionsFor(selectedRepo).map((s) => (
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
          <span>{toast.kind === "deleted" ? "Chat deleted" : `${toast.repo} is ready`}</span>
          <button onClick={onToastAction}>{toast.kind === "deleted" ? "Undo" : "Ask about it"}</button>
        </div>
      )}

      {addingRepo && (
        <AddRepoDialog
          existing={repos.map((r) => r.fullName)}
          onAdd={addRepo}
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
