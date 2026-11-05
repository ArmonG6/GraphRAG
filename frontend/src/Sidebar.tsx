import { useMemo, useState } from "react";
import { groupByDate, matchesSearch, type Chat } from "./api/chats";
import Icon from "./Icon";

interface Props {
  chats: Chat[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onNewChat: () => void;
}

export default function Sidebar({ chats, activeId, onSelect, onNewChat }: Props) {
  const [query, setQuery] = useState("");
  const groups = useMemo(
    () => groupByDate(chats.filter((chat) => !chat.deletedAt && matchesSearch(chat, query))),
    [chats, query],
  );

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
            <h2>{group.label}</h2>
            <ul>
              {group.chats.map((chat) => (
                <li key={chat.id}>
                  <button
                    className={`chat-item${chat.id === activeId ? " active" : ""}`}
                    aria-current={chat.id === activeId ? "page" : undefined}
                    title={chat.title}
                    onClick={() => onSelect(chat.id)}
                  >
                    {chat.title}
                  </button>
                </li>
              ))}
            </ul>
          </section>
        ))}

        {groups.length === 0 && (
          <p className="sidebar-empty">
            {query.trim() ? "No chats match your search." : "Your chats will appear here."}
          </p>
        )}
      </div>
    </nav>
  );
}
