import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import {
  DELETED_KEPT_DAYS,
  daysUntilRemoved,
  deletedChats,
  groupChats,
  matchesSearch,
  type Chat,
} from "./api/chats";
import Icon from "./Icon";

interface Props {
  chats: Chat[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onNewChat: () => void;
  onTogglePin: (id: string) => void;
  onDelete: (id: string) => void;
  onRestore: (id: string) => void;
  onDeleteForever: (id: string) => void;
  /** Called when the history is dragged closed. */
  onClose: () => void;
}

const moreButtonId = (chatId: string) => `chat-more-${chatId}`;

// The history's width, set by dragging its right edge and remembered in this browser.
const DEFAULT_WIDTH = 272;
const MIN_WIDTH = 220;
const MAX_WIDTH = 480;
// Dragged this far past the narrowest width, the history closes when let go.
const CLOSE_BEYOND = 80;
const KEY_STEP = 16;
const WIDTH_KEY = "contribution-intelligence.sidebar-width.v1";

function clampWidth(width: number): number {
  return Math.round(Math.min(Math.max(width, MIN_WIDTH), MAX_WIDTH, window.innerWidth * 0.9));
}

function loadWidth(): number {
  try {
    const saved = Number(localStorage.getItem(WIDTH_KEY));
    if (saved > 0) return clampWidth(saved);
  } catch {
    // Storage blocked: use the default.
  }
  return DEFAULT_WIDTH;
}

function saveWidth(width: number): void {
  try {
    localStorage.setItem(WIDTH_KEY, String(width));
  } catch {
    // Storage blocked: the width lasts until the page is reloaded.
  }
}

export default function Sidebar({
  chats,
  activeId,
  onSelect,
  onNewChat,
  onTogglePin,
  onDelete,
  onRestore,
  onDeleteForever,
  onClose,
}: Props) {
  const [width, setWidth] = useState(loadWidth);
  // While the edge is dragged: where it started, and whether letting go now would close the history.
  const drag = useRef<{ startX: number; startWidth: number } | null>(null);
  const [dragging, setDragging] = useState(false);
  const [willClose, setWillClose] = useState(false);
  const [query, setQuery] = useState("");
  // The chat whose options menu is open, if any.
  const [menuFor, setMenuFor] = useState<string | null>(null);
  const [showDeleted, setShowDeleted] = useState(false);
  // The deleted chat asking "Delete forever?", if any.
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const groups = useMemo(
    () => groupChats(chats.filter((chat) => !chat.deletedAt && matchesSearch(chat, query))),
    [chats, query],
  );
  const deleted = useMemo(() => deletedChats(chats), [chats]);

  // If the history goes away mid-drag, the page mustn't keep the resize cursor.
  useEffect(() => () => document.body.classList.remove("resizing"), []);

  // An open menu closes on a click anywhere else, or on Escape (which returns focus to its button).
  useEffect(() => {
    if (!menuFor) return;
    const chatId = menuFor;
    function onPointerDown(e: PointerEvent) {
      if (!(e.target instanceof Element && e.target.closest(".chat-row.menu-open"))) setMenuFor(null);
    }
    function onKeyDown(e: globalThis.KeyboardEvent) {
      if (e.key !== "Escape") return;
      setMenuFor(null);
      document.getElementById(moreButtonId(chatId))?.focus();
    }
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [menuFor]);

  function resize(next: number) {
    const clamped = clampWidth(next);
    setWidth(clamped);
    saveWidth(clamped);
  }

  function draggedWidth(e: ReactPointerEvent): number {
    return drag.current ? drag.current.startWidth + e.clientX - drag.current.startX : width;
  }

  function onDragStart(e: ReactPointerEvent<HTMLDivElement>) {
    if (e.button !== 0) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { startX: e.clientX, startWidth: width };
    setDragging(true);
    document.body.classList.add("resizing");
  }

  function onDragMove(e: ReactPointerEvent<HTMLDivElement>) {
    if (!drag.current) return;
    const next = draggedWidth(e);
    setWillClose(next < MIN_WIDTH - CLOSE_BEYOND);
    setWidth(clampWidth(next));
  }

  function onDragEnd(e: ReactPointerEvent<HTMLDivElement>, cancelled = false) {
    if (!drag.current) return;
    const next = draggedWidth(e);
    const startWidth = drag.current.startWidth;
    drag.current = null;
    setDragging(false);
    setWillClose(false);
    document.body.classList.remove("resizing");
    if (cancelled) {
      setWidth(startWidth);
    } else if (next < MIN_WIDTH - CLOSE_BEYOND) {
      onClose(); // the saved width stays what it was before this drag
    } else {
      resize(next);
    }
  }

  function onResizeKey(e: ReactKeyboardEvent<HTMLDivElement>) {
    const next =
      e.key === "ArrowLeft" ? width - KEY_STEP
      : e.key === "ArrowRight" ? width + KEY_STEP
      : e.key === "Home" ? MIN_WIDTH
      : e.key === "End" ? MAX_WIDTH
      : null;
    if (next === null) return;
    e.preventDefault();
    resize(next);
  }

  return (
    <nav
      className={`sidebar${dragging ? " dragging" : ""}${willClose ? " will-close" : ""}`}
      style={{ width }}
      aria-label="Chat history"
    >
      <div
        className="sidebar-resizer"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize chat history"
        aria-valuemin={MIN_WIDTH}
        aria-valuemax={MAX_WIDTH}
        aria-valuenow={width}
        tabIndex={0}
        title="Drag to resize · double-click to reset"
        onPointerDown={onDragStart}
        onPointerMove={onDragMove}
        onPointerUp={(e) => onDragEnd(e)}
        onPointerCancel={(e) => onDragEnd(e, true)}
        onDoubleClick={() => resize(DEFAULT_WIDTH)}
        onKeyDown={onResizeKey}
      />
      <button className="sidebar-new" onClick={onNewChat}>
        <Icon name="plus" />
        New chat
      </button>

      <label className="sidebar-search">
        <Icon name="search" />
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search chats"
          aria-label="Search chats"
        />
      </label>

      <div className="sidebar-list">
        {groups.map((group) => (
          <section key={group.label} className="chat-group">
            <h2>
              {group.pinned && <Icon name="pin" />}
              {group.label}
            </h2>
            <ul>
              {group.chats.map((chat) => {
                const isActive = chat.id === activeId;
                const menuOpen = chat.id === menuFor;
                return (
                  <li
                    key={chat.id}
                    className={`chat-row${isActive ? " active" : ""}${menuOpen ? " menu-open" : ""}`}
                  >
                    <button
                      className="chat-item"
                      aria-current={isActive ? "page" : undefined}
                      title={chat.title}
                      onClick={() => onSelect(chat.id)}
                    >
                      {chat.title}
                    </button>
                    <button
                      id={moreButtonId(chat.id)}
                      className="chat-more"
                      aria-label={`Options for "${chat.title}"`}
                      aria-haspopup="menu"
                      aria-expanded={menuOpen}
                      title="Options"
                      onClick={() => setMenuFor(menuOpen ? null : chat.id)}
                    >
                      <Icon name="more" />
                    </button>
                    {menuOpen && (
                      <div className="chat-menu" role="menu" aria-label={`Options for "${chat.title}"`}>
                        <button
                          role="menuitem"
                          autoFocus
                          onClick={() => {
                            onTogglePin(chat.id);
                            setMenuFor(null);
                          }}
                        >
                          <Icon name={chat.pinned ? "unpin" : "pin"} />
                          {chat.pinned ? "Unpin" : "Pin"}
                        </button>
                        <button
                          role="menuitem"
                          className="danger"
                          onClick={() => {
                            onDelete(chat.id);
                            setMenuFor(null);
                          }}
                        >
                          <Icon name="trash" />
                          Delete
                        </button>
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        ))}

        {groups.length === 0 && (
          <p className="sidebar-empty">
            {query.trim() ? "No chats match your search." : "Your chats will appear here."}
          </p>
        )}
      </div>

      {deleted.length > 0 && (
        <section className="deleted">
          <button className="deleted-toggle" aria-expanded={showDeleted} onClick={() => setShowDeleted((s) => !s)}>
            <Icon name="trash" />
            Recently deleted
            <span className="deleted-count">{deleted.length}</span>
            <Icon name="chevron" />
          </button>

          {showDeleted && (
            <div className="deleted-panel">
              <p className="deleted-note">Deleted chats are removed for good after {DELETED_KEPT_DAYS} days.</p>
              <ul>
                {deleted.map((chat) =>
                  confirmId === chat.id ? (
                    <li key={chat.id} className="deleted-row confirming">
                      <span className="deleted-confirm">Delete “{chat.title}” forever? This can’t be undone.</span>
                      <div className="deleted-confirm-actions">
                        <button
                          className="danger"
                          onClick={() => {
                            onDeleteForever(chat.id);
                            setConfirmId(null);
                          }}
                        >
                          Delete forever
                        </button>
                        <button autoFocus onClick={() => setConfirmId(null)}>
                          Cancel
                        </button>
                      </div>
                    </li>
                  ) : (
                    <li key={chat.id} className="deleted-row">
                      <div className="deleted-text">
                        <span className="deleted-title" title={chat.title}>
                          {chat.title}
                        </span>
                        <span className="deleted-days">
                          {daysUntilRemoved(chat) === 1 ? "1 day left" : `${daysUntilRemoved(chat)} days left`}
                        </span>
                      </div>
                      <button
                        className="deleted-action"
                        title="Restore"
                        aria-label={`Restore "${chat.title}"`}
                        onClick={() => onRestore(chat.id)}
                      >
                        <Icon name="restore" />
                      </button>
                      <button
                        className="deleted-action danger"
                        title="Delete forever"
                        aria-label={`Delete "${chat.title}" forever`}
                        onClick={() => setConfirmId(chat.id)}
                      >
                        <Icon name="trash" />
                      </button>
                    </li>
                  ),
                )}
              </ul>
            </div>
          )}
        </section>
      )}
    </nav>
  );
}
