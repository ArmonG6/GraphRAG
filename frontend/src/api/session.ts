// Who is signed in. Simulated, like api/repos.ts: no account is checked, and the session is
// kept in this browser. Only this file knows that, so real sign-in (company SSO, GitHub)
// later changes this file and leaves the components alone.

export type SignInMethod = "microsoft" | "github" | "email";

export interface Session {
  name: string;
  email: string;
  method: SignInMethod;
  /** ISO time. */
  signedInAt: string;
}

const SESSION_KEY = "contribution-intelligence.session.v1";
const LAST_METHOD_KEY = "contribution-intelligence.last-sign-in.v1";

// How long the pretend sign-in takes, so the buttons' busy state shows.
const SIGN_IN_MS = 900;

// Storage can be blocked (private windows, strict settings): the app then just forgets.
function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string | null) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    // Not saved; the session lasts until the page is reloaded.
  }
}

export function loadSession(): Session | null {
  try {
    const raw = read(SESSION_KEY);
    return raw ? (JSON.parse(raw) as Session) : null;
  } catch {
    return null;
  }
}

export function signOut() {
  write(SESSION_KEY, null);
}

/** The method used last time, shown as "Last used" on the sign-in page. */
export function lastMethod(): SignInMethod | null {
  const method = read(LAST_METHOD_KEY);
  return method === "microsoft" || method === "github" || method === "email" ? method : null;
}

export function isWorkEmail(email: string): boolean {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim());
}

/** "ada.park@acme.com" -> "Ada Park". */
function nameFromEmail(email: string): string {
  return email
    .split("@")[0]
    .split(/[._-]+/)
    .filter(Boolean)
    .map((part) => part[0].toUpperCase() + part.slice(1))
    .join(" ");
}

const DEMO_ACCOUNT = { name: "Demo User", email: "demo.user@client.example" };

/** Pretend to sign in. `email` is only used by the email link. */
export function signIn(method: SignInMethod, email?: string): Promise<Session> {
  const account = method === "email" && email ? { name: nameFromEmail(email), email: email.trim() } : DEMO_ACCOUNT;
  const session: Session = { ...account, method, signedInAt: new Date().toISOString() };
  return new Promise((resolve) =>
    setTimeout(() => {
      write(SESSION_KEY, JSON.stringify(session));
      write(LAST_METHOD_KEY, method);
      resolve(session);
    }, SIGN_IN_MS),
  );
}

export function initials(name: string): string {
  const parts = name.split(/\s+/).filter(Boolean);
  return (parts.length > 1 ? parts[0][0] + parts[parts.length - 1][0] : name.slice(0, 2)).toUpperCase();
}
