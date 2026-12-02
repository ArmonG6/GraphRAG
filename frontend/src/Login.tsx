import { useState, type FormEvent, type ReactElement } from "react";
import { register, logIn } from "./api/auth";
import { isWorkEmail, lastMethod, saveSession, signIn, type Session, type SignInMethod } from "./api/session";
import Icon from "./Icon";
import ThemeSwitch from "./ThemeSwitch";

const MISSION =
  "To help clients succeed via quality, competence, and objectivity in IT, business processes, and management solutions.";

// --- The picture on the left: people linked to the parts of a codebase they know ----------

const PEOPLE = [
  { id: "ap", label: "AP", x: 70, y: 64 },
  { id: "jk", label: "JK", x: 160, y: 150 },
  { id: "sl", label: "SL", x: 56, y: 222 },
  { id: "mr", label: "MR", x: 168, y: 268 },
];

const COMPONENTS = [
  { id: "api", x: 312, y: 50 },
  { id: "cache", x: 326, y: 128 },
  { id: "billing", x: 304, y: 206 },
  { id: "docs", x: 320, y: 278 },
];

const LINKS: [string, string][] = [
  ["ap", "api"],
  ["ap", "cache"],
  ["jk", "api"],
  ["jk", "cache"],
  ["jk", "billing"],
  ["sl", "billing"],
  ["sl", "cache"],
  ["mr", "billing"],
  ["mr", "docs"],
];

function at(id: string) {
  return [...PEOPLE, ...COMPONENTS].find((n) => n.id === id)!;
}

function BrandGraph() {
  return (
    <svg className="login-graph" viewBox="0 0 400 320" aria-hidden>
      <defs>
        <linearGradient id="login-link" gradientUnits="userSpaceOnUse" x1="60" y1="0" x2="330" y2="0">
          <stop offset="0" stopColor="var(--red)" />
          <stop offset="1" stopColor="var(--purple)" />
        </linearGradient>
      </defs>
      {LINKS.map(([from, to], i) => {
        const a = at(from);
        const b = at(to);
        return (
          <line
            key={`${from}-${to}`}
            className="login-link"
            x1={a.x}
            y1={a.y}
            x2={b.x - 34}
            y2={b.y}
            style={{ animationDelay: `${-i * 0.7}s` }}
          />
        );
      })}
      {COMPONENTS.map((c, i) => (
        <g key={c.id} className="login-node" style={{ animationDelay: `${0.3 + i * 0.12}s` }}>
          <rect x={c.x - 34} y={c.y - 13} width="68" height="26" />
          <text x={c.x} y={c.y + 4}>
            {c.id}
          </text>
        </g>
      ))}
      {PEOPLE.map((p, i) => (
        <g key={p.id} className="login-node person" style={{ animationDelay: `${i * 0.12}s` }}>
          <circle cx={p.x} cy={p.y} r="17" />
          <text x={p.x} y={p.y + 4}>
            {p.label}
          </text>
        </g>
      ))}
    </svg>
  );
}

// --- Sign-in buttons ---------------------------------------------------------------------

function MicrosoftMark() {
  return (
    <svg className="provider-mark" viewBox="0 0 16 16" aria-hidden>
      <rect x="1" y="1" width="6.5" height="6.5" fill="#f25022" />
      <rect x="8.5" y="1" width="6.5" height="6.5" fill="#7fba00" />
      <rect x="1" y="8.5" width="6.5" height="6.5" fill="#00a4ef" />
      <rect x="8.5" y="8.5" width="6.5" height="6.5" fill="#ffb900" />
    </svg>
  );
}

function GitHubMark() {
  return (
    <svg className="provider-mark" viewBox="0 0 16 16" aria-hidden>
      <path
        fill="currentColor"
        d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8Z"
      />
    </svg>
  );
}

const PROVIDERS: { method: "microsoft" | "github"; label: string; Mark: () => ReactElement }[] = [
  { method: "microsoft", label: "Continue with Microsoft", Mark: MicrosoftMark },
  { method: "github", label: "Continue with GitHub", Mark: GitHubMark },
];

export default function Login({ onSignedIn }: { onSignedIn: (session: Session) => void }) {
  const [busy, setBusy] = useState<SignInMethod | null>(null);
  const [email, setEmail] = useState("");
  const [emailError, setEmailError] = useState<string | null>(null);
  // The address a sign-in link was "sent" to: shows the check-your-inbox step.
  const [sentTo, setSentTo] = useState<string | null>(null);
  const [last] = useState(lastMethod);
  const [mode, setMode] = useState<"signin" | "register">("signin");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [formError, setFormError] = useState<string | null>(null);

  async function continueWith(method: Exclude<SignInMethod, "password">) {
    setBusy(method);
    onSignedIn(await signIn(method, sentTo ?? undefined));
  }

  async function submitPassword(e: FormEvent) {
    e.preventDefault();
    setFormError(null);
    setBusy("password");
    try {
      const account =
        mode === "register" ? await register(username, password, displayName) : await logIn(username, password);
      onSignedIn(
        saveSession({
          name: account.user.display_name,
          username: account.user.username,
          method: "password",
          token: account.token,
          signedInAt: new Date().toISOString(),
        }),
      );
    } catch (error) {
      setFormError(error instanceof Error ? error.message : "Sign-in failed.");
      setBusy(null);
    }
  }

  function sendLink(e: FormEvent) {
    e.preventDefault();
    if (!isWorkEmail(email)) {
      setEmailError("Enter your work email, like name@company.com.");
      return;
    }
    setEmailError(null);
    setSentTo(email.trim());
  }

  return (
    <div className="login">
      <aside className="login-brand">
        <div className="login-brand-top">
          <div className="logo">CGI</div>
          <span className="login-product">Contribution Intelligence</span>
        </div>

        <div className="login-pitch">
          <h1>Your codebase, explained by the people who built it.</h1>
          <p>
            Ask about the people, commits and components behind any repository. Every answer links back to its
            source.
          </p>
          <BrandGraph />
        </div>

        <blockquote className="login-mission">
          <span className="login-mission-label">Our mission</span>
          {MISSION}
        </blockquote>
      </aside>

      <main className="login-panel">
        <div className="login-card">
          <div className="login-card-logo">
            <div className="logo">CGI</div>
          </div>

          {sentTo ? (
            <>
              <h2>Check your inbox</h2>
              <p className="login-lead">
                We sent a sign-in link to <b>{sentTo}</b>. It expires in 15 minutes.
              </p>
              <button className="login-primary" onClick={() => continueWith("email")} disabled={busy !== null}>
                {busy === "email" ? <span className="spinner" aria-label="Signing in" /> : "Open the link (demo)"}
              </button>
              <button className="login-text-button" onClick={() => setSentTo(null)} disabled={busy !== null}>
                Use a different email
              </button>
            </>
          ) : (
            <>
              <h2>{mode === "register" ? "Create an account" : "Sign in"}</h2>
              <p className="login-lead">
                {mode === "register"
                  ? "Choose a username and password. They are stored in this app's database."
                  : "Sign in with your username and password."}
              </p>

              <form className="login-email" onSubmit={submitPassword} noValidate>
                <label htmlFor="login-username">Username</label>
                <input
                  id="login-username"
                  autoComplete="username"
                  placeholder="ada.park"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  disabled={busy !== null}
                />
                {mode === "register" && (
                  <>
                    <label htmlFor="login-display-name">Display name (optional)</label>
                    <input
                      id="login-display-name"
                      autoComplete="name"
                      placeholder="Ada Park"
                      value={displayName}
                      onChange={(e) => setDisplayName(e.target.value)}
                      disabled={busy !== null}
                    />
                  </>
                )}
                <label htmlFor="login-password">Password</label>
                <input
                  id="login-password"
                  type="password"
                  autoComplete={mode === "register" ? "new-password" : "current-password"}
                  placeholder={mode === "register" ? "At least 8 characters" : ""}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  aria-invalid={formError !== null}
                  aria-describedby={formError ? "login-password-error" : undefined}
                  disabled={busy !== null}
                />
                {formError && (
                  <p id="login-password-error" className="login-error" role="alert">
                    <Icon name="alert" />
                    {formError}
                  </p>
                )}
                <button className="login-primary" disabled={busy !== null || !username.trim() || !password}>
                  {busy === "password" ? (
                    <span className="spinner" aria-label="Signing in" />
                  ) : mode === "register" ? (
                    "Create account"
                  ) : (
                    "Sign in"
                  )}
                </button>
                <button
                  type="button"
                  className="login-text-button"
                  onClick={() => {
                    setMode(mode === "register" ? "signin" : "register");
                    setFormError(null);
                  }}
                  disabled={busy !== null}
                >
                  {mode === "register" ? "Already have an account? Sign in" : "No account yet? Create one"}
                </button>
              </form>

              <div className="login-divider">
                <span>or use a demo sign-in</span>
              </div>

              <div className="login-providers">
                {PROVIDERS.map(({ method, label, Mark }) => (
                  <button
                    key={method}
                    className="login-provider"
                    onClick={() => continueWith(method)}
                    disabled={busy !== null}
                  >
                    {busy === method ? <span className="spinner" aria-hidden /> : <Mark />}
                    <span>{busy === method ? "Signing in…" : label}</span>
                    {last === method && busy === null && <span className="login-last">Last used</span>}
                  </button>
                ))}
              </div>

              <div className="login-divider">
                <span>or</span>
              </div>

              <form className="login-email" onSubmit={sendLink} noValidate>
                <label htmlFor="login-email">
                  Work email
                  {last === "email" && <span className="login-last">Last used</span>}
                </label>
                <input
                  id="login-email"
                  type="email"
                  autoComplete="email"
                  placeholder="name@company.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  aria-invalid={emailError !== null}
                  aria-describedby={emailError ? "login-email-error" : undefined}
                  disabled={busy !== null}
                />
                {emailError && (
                  <p id="login-email-error" className="login-error">
                    <Icon name="alert" />
                    {emailError}
                  </p>
                )}
                <button className="login-primary" disabled={busy !== null}>
                  Email me a sign-in link
                </button>
              </form>
            </>
          )}

          <ul className="login-trust">
            <li>
              <Icon name="check" />
              Read-only access to your repositories
            </li>
            <li>
              <Icon name="check" />
              Answers cite the commits and pull requests behind them
            </li>
          </ul>

          <p className="login-footer">
            No access yet? <a href="mailto:">Request access</a> from your administrator.
          </p>
        </div>
        <p className="login-demo-note">Microsoft, GitHub and email sign-in are demo only: no account is checked.</p>
        <ThemeSwitch />
      </main>
    </div>
  );
}
