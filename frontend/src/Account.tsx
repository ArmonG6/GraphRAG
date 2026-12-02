import { useEffect, useRef, useState } from "react";
import { initials, type Session } from "./api/session";
import ThemeSwitch from "./ThemeSwitch";

const METHOD_LABEL = {
  password: "username and password",
  microsoft: "Microsoft",
  github: "GitHub",
  email: "email link",
} as const;

/** The signed-in person, in the header: their initials, opening a menu with Sign out. */
export default function Account({ session, onSignOut }: { session: Session; onSignOut: () => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  // Close on a click elsewhere or Escape.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className="account" ref={ref}>
      <button
        className="account-button"
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="menu"
        aria-expanded={open}
        title={session.name}
      >
        {initials(session.name)}
      </button>
      {open && (
        <div className="account-menu" role="menu">
          <div className="account-who">
            <b>{session.name}</b>
            <span>{session.username ?? session.email}</span>
            <span className="account-method">Signed in with {METHOD_LABEL[session.method]}</span>
          </div>
          <div className="account-section">
            <span className="account-section-label">Appearance</span>
            <ThemeSwitch />
          </div>
          <button role="menuitem" onClick={onSignOut}>
            Sign out
          </button>
        </div>
      )}
    </div>
  );
}
