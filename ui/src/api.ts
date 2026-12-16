// The interface's client for MCParr's /api/v1. Every path is relative to the page, so the
// interface works under any URL base. The CSRF token lives in memory only.

export class ApiError extends Error {
  readonly status: number;
  readonly retryAfter: number | null;

  constructor(status: number, message: string, retryAfter: number | null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

export interface Session {
  username: string;
  csrf_token: string;
}

export interface HealthMessage {
  key: string;
  severity: "warning" | "error";
  message: string;
}

export interface SystemStatus {
  version: string;
  python: string;
  platform: string;
  data_directory: string;
  started_at: number;
  health: HealthMessage[];
}

export type LogLevel = "DEBUG" | "INFO" | "WARNING" | "ERROR" | "CRITICAL";

export interface LogRecord {
  id: number;
  time: number;
  level: LogLevel;
  logger: string;
  process: string;
  message: string;
}

export interface LogPage {
  records: LogRecord[];
  next_before: number | null;
}

let csrfToken: string | null = null;

function apiUrl(path: string): URL {
  return new URL(`api/v1/${path}`, document.baseURI);
}

async function request<T>(method: "GET" | "POST", path: string, body?: object): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && csrfToken !== null) {
    headers["X-CSRF-Token"] = csrfToken;
  }
  const init: RequestInit = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
  }
  const response = await fetch(apiUrl(path), init);
  if (response.status === 204) {
    return undefined as T;
  }
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const message =
      data !== null && typeof data === "object" && "error" in data && typeof data.error === "string"
        ? data.error
        : `request failed (${response.status})`;
    const retry = Number(response.headers.get("Retry-After"));
    throw new ApiError(response.status, message, Number.isFinite(retry) && retry > 0 ? retry : null);
  }
  return data as T;
}

function remember(session: Session): Session {
  csrfToken = session.csrf_token;
  return session;
}

export async function currentSession(): Promise<Session | null> {
  try {
    return remember(await request<Session>("GET", "session"));
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      csrfToken = null;
      return null;
    }
    throw error;
  }
}

export async function setupRequired(): Promise<boolean> {
  try {
    await request<{ setup_required: boolean }>("GET", "setup");
    return true;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      return false;
    }
    throw error;
  }
}

export async function setup(token: string, username: string, password: string): Promise<Session> {
  return remember(await request<Session>("POST", "setup", { token, username, password }));
}

export async function login(username: string, password: string): Promise<Session> {
  return remember(await request<Session>("POST", "login", { username, password }));
}

export async function logout(): Promise<void> {
  await request<undefined>("POST", "logout");
  csrfToken = null;
}

export function systemStatus(): Promise<SystemStatus> {
  return request<SystemStatus>("GET", "system/status");
}

export function systemLogs(level: LogLevel, before: number | null): Promise<LogPage> {
  const query = new URLSearchParams({ level, limit: "100" });
  if (before !== null) {
    query.set("before", String(before));
  }
  return request<LogPage>("GET", `system/logs?${query.toString()}`);
}
