import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { askQuestion } from "./api/client";
import { loadChats, newChat, newId, saveChats, type Chat, type ChatMessage } from "./api/chats";
import type { ChatTurn } from "./api/types";
import AssistantMessage from "./AssistantMessage";
import Icon from "./Icon";
import Sidebar from "./Sidebar";

const SUGGESTIONS = ["What did Ada work on?", "Who is the expert on billing?", "Which PR added retries?"];

// Narrower than this, the chat history opens over the chat instead of beside it.
const WIDE_SCREEN = "(min-width: 900px)";

// How long "Chat deleted · Undo" stays up.
const UNDO_MS = 6000;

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

export default function App() {
  const [chats, setChats] = useState<Chat[]>(loadChats);
  // null: a new chat, saved to the history when its first question is sent.
  const [activeId, setActiveId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  // Chats waiting for an answer. An answer lands in its own chat, even if another chat is open by then.
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set());
  // The newest answer, which types itself out; answers reopened from the history show at once.
  const [freshId, setFreshId] = useState<string | null>(null);
  const [sidebarOpen, setSidebarOpen] = useState(isWideScreen);
  // The chat just deleted, while its Undo is offered. wasOpen: Undo reopens it.
  const [undo, setUndo] = useState<{ chatId: string; wasOpen: boolean } | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  const active = chats.find((chat) => chat.id === activeId && !chat.deletedAt) ?? null;
  const messages = active?.messages ?? [];
  const loading = active !== null && pending.has(active.id);

  useEffect(() => {
    saveChats(chats);
  }, [chats]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, loading]);

  useEffect(() => {
    if (!undo) return;
    const timer = setTimeout(() => setUndo(null), UNDO_MS);
    return () => clearTimeout(timer);
  }, [undo]);

  // Called while an answer types out, so the newest text stays in view.
  const scrollToBottom = useCallback(() => {
    bottomRef.current?.scrollIntoView({ block: "end" });
  }, []);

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
    if (!chatId) {
      const chat = newChat(question);
      chatId = chat.id;
      setChats((prev) => [chat, ...prev]);
      setActiveId(chat.id);
    }
    const id = chatId;

    addMessage(id, { id: newId(), role: "user", text: question });
    setInput("");
    setPending((prev) => new Set(prev).add(id));
    try {
      const response = await askQuestion({ question, history });
      const message: ChatMessage = { id: newId(), role: "assistant", response };
      addMessage(id, message);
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
    setUndo({ chatId: id, wasOpen });
  }

  function restoreChat(id: string) {
    changeChat(id, () => ({ deletedAt: null }));
    setUndo((current) => (current?.chatId === id ? null : current));
  }

  function deleteForever(id: string) {
    setChats((prev) => prev.filter((chat) => chat.id !== id));
    setUndo((current) => (current?.chatId === id ? null : current));
  }

  function undoDelete() {
    if (!undo) return;
    restoreChat(undo.chatId);
    if (undo.wasOpen) setActiveId(undo.chatId);
  }

  function closeSidebarOnNarrowScreen() {
    if (!isWideScreen()) setSidebarOpen(false);
  }

  function startNewChat() {
    setActiveId(null);
    setInput("");
    closeSidebarOnNarrowScreen();
  }

  function openChat(id: string) {
    setActiveId(id);
    closeSidebarOnNarrowScreen();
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
          <div>
            <h1>Contribution Intelligence</h1>
            <p className="subtitle">Ask who works on what, who knows what, and what changed.</p>
          </div>
          {!sidebarOpen && (
            <button className="new-chat" onClick={startNewChat} disabled={!active}>
              <span aria-hidden>+</span> New chat
            </button>
          )}
        </header>

        <div className="messages">
          <div className="messages-inner">
            {messages.length === 0 && !loading && (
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
                <AssistantMessage
                  key={m.id}
                  response={m.response}
                  animate={m.id === freshId}
                  onGrow={scrollToBottom}
                />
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

      {undo && (
        <div className="toast" role="status">
          <span>Chat deleted</span>
          <button onClick={undoDelete}>Undo</button>
        </div>
      )}
    </div>
  );
}
