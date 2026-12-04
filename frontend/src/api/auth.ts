// Local accounts: register and sign in with a username and password. The backend keeps them
// in rag_db (backend/app/auth.py); this file only calls it.

import { API_URL } from "./client";

export interface AccountUser {
  id: number;
  username: string;
  display_name: string;
}

export interface AccountResponse {
  token: string;
  user: AccountUser;
}

const UNREACHABLE = "The backend is not reachable. Start the API as described in docs/local-setup.md.";

async function post(path: string, body?: unknown, token?: string): Promise<Response> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = `Bearer ${token}`;

  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      method: "POST",
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Error(UNREACHABLE);
  }
  if (!res.ok) {
    const detail = await res.json().then((data) => data?.detail, () => undefined);
    throw new Error(typeof detail === "string" ? detail : `Request failed (${res.status}).`);
  }
  return res;
}

export async function register(username: string, password: string, displayName: string): Promise<AccountResponse> {
  const res = await post("/auth/register", {
    username,
    password,
    display_name: displayName.trim() || undefined,
  });
  return (await res.json()) as AccountResponse;
}

export async function logIn(username: string, password: string): Promise<AccountResponse> {
  const res = await post("/auth/login", { username, password });
  return (await res.json()) as AccountResponse;
}

/** Ends the session on the server. Best effort: the browser forgets the token either way. */
export async function logOutOnServer(token: string): Promise<void> {
  await post("/auth/logout", undefined, token).catch(() => undefined);
}
