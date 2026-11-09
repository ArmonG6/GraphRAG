import { useState } from "react";
import { loadSession, signOut, type Session } from "./api/session";
import App from "./App";
import Login from "./Login";

/** The sign-in page until someone signs in, then the app. */
export default function Root() {
  const [session, setSession] = useState<Session | null>(loadSession);

  if (!session) return <Login onSignedIn={setSession} />;
  return (
    <App
      session={session}
      onSignOut={() => {
        signOut();
        setSession(null);
      }}
    />
  );
}
