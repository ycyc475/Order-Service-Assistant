export type Channel = "USER" | "OPERATOR";

export interface AuthSession {
  token: string;
  channel: Channel;
  tenant_id: string;
  actor_id: string;
  username: string;
  role: "USER" | "APPROVER" | "HUMAN_AGENT" | "SUPERVISOR";
  display_name: string;
}

const STORAGE_KEYS: Record<Channel, string> = {
  USER: "support_agent_user_session",
  OPERATOR: "support_agent_operator_session",
};

export function loadSession(channel: Channel): AuthSession | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEYS[channel]);
    if (!raw) return null;
    return JSON.parse(raw) as AuthSession;
  } catch {
    return null;
  }
}

export function saveSession(session: AuthSession): void {
  localStorage.setItem(STORAGE_KEYS[session.channel], JSON.stringify(session));
}

export function clearSession(channel: Channel): void {
  localStorage.removeItem(STORAGE_KEYS[channel]);
}

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

export async function apiRequest<T>(
  path: string,
  options: {
    method?: "GET" | "POST" | "PUT" | "DELETE";
    body?: unknown;
    channel?: Channel;
    tokenOverride?: string;
  } = {},
): Promise<T> {
  const headers: Record<string, string> = {};
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const token =
    options.tokenOverride ?? (options.channel ? loadSession(options.channel)?.token : undefined);
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const res = await fetch(path, {
    method: options.method ?? "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });

  if (res.status === 401 && options.channel) {
    clearSession(options.channel);
  }

  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }

  if (!res.ok) {
    const detail =
      typeof parsed === "object" && parsed !== null && "detail" in parsed
        ? String((parsed as { detail: unknown }).detail)
        : `HTTP ${res.status}`;
    throw new ApiError(res.status, detail);
  }

  return parsed as T;
}

export const STATUS_COLORS: Record<string, string> = {
  OPEN: "bg-sky-100 text-sky-800 border-sky-200",
  IN_PROGRESS: "bg-blue-100 text-blue-800 border-blue-200",
  WAITING_USER: "bg-amber-100 text-amber-800 border-amber-200",
  PENDING_APPROVAL: "bg-orange-100 text-orange-800 border-orange-200",
  ESCALATED: "bg-rose-100 text-rose-800 border-rose-200",
  RESOLVED: "bg-emerald-100 text-emerald-800 border-emerald-200",
  CLOSED: "bg-slate-200 text-slate-700 border-slate-300",
  CANCELLED: "bg-zinc-200 text-zinc-600 border-zinc-300",
};
