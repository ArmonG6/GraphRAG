import { useEffect, useMemo, useState } from "react";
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
}

const moreButtonId = (chatId: string) => `chat-more-${chatId}`;

export default function Sidebar({
  chats,
  activeId,
  onSelect,
  onNewChat,
  onTogglePin,
  onDelete,
  onRestore,
  onDeleteForever,
}: Props) {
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

  return (
    <nav className="sidebar" aria-label="Chat history">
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
