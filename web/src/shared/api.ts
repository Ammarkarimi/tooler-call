// Typed client for the Tooler server API (contract: docs/API.md).
//
// Both apps import `api`. The user app calls `useAuthMode("user")` (the default),
// the admin app calls `useAuthMode("admin")` once at startup; that decides which
// stored token is sent.

import type {
  AdminSettings,
  AdminSettingsPatch,
  AdminStatus,
  ApiErrorBody,
  AuthToken,
  BenchmarkTask,
  CreateJobRequest,
  CreateRunRequest,
  Example,
  Health,
  Job,
  JobDetail,
  KeyTestResult,
  PublicConfig,
  RunDetail,
  RunList,
  RunListQuery,
  RunSummary,
  SecretName,
  SecretStatus,
  ToolCard,
  ToolRunRequest,
  ToolRunResult,
  Upload,
  UsageReport,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

// ---------------------------------------------------------------- tokens
const USER_TOKEN_KEY = "tooler.userToken";
const ADMIN_TOKEN_KEY = "tooler.adminToken";

type AuthMode = "user" | "admin";
let authMode: AuthMode = "user";
let unauthorizedHandler: ((error: ApiError) => void) | null = null;

export function useAuthMode(mode: AuthMode): void {
  authMode = mode;
}

/** Called whenever a request fails with 401 (e.g. to send the admin to the login screen). */
export function onUnauthorized(handler: ((error: ApiError) => void) | null): void {
  unauthorizedHandler = handler;
}

/** Report a 401 seen outside `request()` (the event stream uses this). */
export function notifyUnauthorized(error: ApiError): void {
  unauthorizedHandler?.(error);
}

function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string | null): void {
  try {
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch {
    /* storage unavailable (private mode) */
  }
}

export const tokens = {
  getUser: () => read(USER_TOKEN_KEY),
  setUser: (token: string | null) => write(USER_TOKEN_KEY, token),
  getAdmin: () => read(ADMIN_TOKEN_KEY),
  setAdmin: (token: string | null) => write(ADMIN_TOKEN_KEY, token),
  /** The token this app sends: the admin token in the admin app; in the user app the
   *  user token, else an admin token (an admin can use the user app without a code). */
  current: (): string | null =>
    authMode === "admin" ? read(ADMIN_TOKEN_KEY) : read(USER_TOKEN_KEY) ?? read(ADMIN_TOKEN_KEY),
};

/** Append `?token=` to API URLs that the browser loads directly (img src, downloads). */
export function withToken(url: string | null | undefined): string {
  if (!url) return "";
  const token = tokens.current();
  if (!token || !url.startsWith("/api/")) return url;
  return url + (url.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(token);
}

// ---------------------------------------------------------------- core request
type Body = unknown;

function query(params: Record<string, string | number | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

export async function request<T>(method: string, path: string, body?: Body, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  const token = tokens.current();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body;
  } else if (body !== undefined) {
    headers.set("Content-Type", "application/json");
    payload = JSON.stringify(body);
  }
  let response: Response;
  try {
    response = await fetch(path, { ...init, method, headers, body: payload });
  } catch {
    throw new ApiError(0, "network_error", "Cannot reach the Tooler server. Is it running?");
  }
  if (response.status === 204) return undefined as T;
  const text = await response.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (!response.ok) {
    const err = (data as ApiErrorBody | null)?.error;
    if (!err && [502, 503, 504].includes(response.status)) {
      // A proxy (e.g. the Vite dev server) answered because the Tooler server is down.
      throw new ApiError(0, "network_error", "Cannot reach the Tooler server. Is it running?");
    }
    const error = new ApiError(
      response.status,
      err?.code ?? "http_error",
      err?.message ?? (typeof data === "string" && data ? data : `Request failed (HTTP ${response.status})`),
    );
    if (response.status === 401 && unauthorizedHandler) unauthorizedHandler(error);
    throw error;
  }
  return data as T;
}

const get = <T>(path: string) => request<T>("GET", path);
const post = <T>(path: string, body?: Body) => request<T>("POST", path, body ?? {});
const put = <T>(path: string, body?: Body) => request<T>("PUT", path, body ?? {});
const patch = <T>(path: string, body?: Body) => request<T>("PATCH", path, body ?? {});
const del = <T>(path: string) => request<T>("DELETE", path);

// ---------------------------------------------------------------- endpoints
export const api = {
  health: () => get<Health>("/api/health"),
  config: () => get<PublicConfig>("/api/config"),
  loginUser: (access_code: string) => post<AuthToken>("/api/auth/user", { access_code }),
  tools: () => get<ToolCard[]>("/api/tools"),
  examples: () => get<Example[]>("/api/examples"),

  upload: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<Upload>("POST", "/api/uploads", form);
  },

  createRun: (body: CreateRunRequest) => post<RunSummary>("/api/runs", body),
  listRuns: (q: RunListQuery = {}) =>
    get<RunList>(`/api/runs${query({ limit: q.limit, offset: q.offset, status: q.status, q: q.q })}`),
  getRun: (id: string) => get<RunDetail>(`/api/runs/${encodeURIComponent(id)}`),
  cancelRun: (id: string) => post<RunSummary>(`/api/runs/${encodeURIComponent(id)}/cancel`),
  deleteRun: (id: string) => del<void>(`/api/runs/${encodeURIComponent(id)}`),
  transcriptUrl: (id: string) => withToken(`/api/runs/${encodeURIComponent(id)}/transcript.md`),

  admin: {
    status: () => get<AdminStatus>("/api/admin/status"),
    setup: (setup_code: string, password: string) => post<AuthToken>("/api/admin/setup", { setup_code, password }),
    login: (password: string) => post<AuthToken>("/api/admin/login", { password }),
    me: () => get<{ role: "admin"; expires_at: string }>("/api/admin/me"),
    changePassword: (current_password: string, new_password: string) =>
      post<AuthToken>("/api/admin/password", { current_password, new_password }),

    secrets: () => get<SecretStatus[]>("/api/admin/secrets"),
    setSecret: (name: SecretName, value: string, validate = true) =>
      put<SecretStatus>(`/api/admin/secrets/${name}`, { value, validate }),
    deleteSecret: (name: SecretName) => del<SecretStatus>(`/api/admin/secrets/${name}`),
    testOpenAIKey: () => post<KeyTestResult>("/api/admin/secrets/OPENAI_API_KEY/test"),

    settings: () => get<AdminSettings>("/api/admin/settings"),
    updateSettings: (body: AdminSettingsPatch) => patch<AdminSettings>("/api/admin/settings", body),

    runTool: (name: string, body: ToolRunRequest) =>
      post<ToolRunResult>(`/api/admin/tools/${encodeURIComponent(name)}/run`, body),

    usage: (days = 30) => get<UsageReport>(`/api/admin/usage${query({ days })}`),

    benchmarks: () => get<BenchmarkTask[]>("/api/admin/benchmarks"),
    createJob: (body: CreateJobRequest) => post<Job>("/api/admin/jobs", body),
    listJobs: () => get<Job[]>("/api/admin/jobs"),
    getJob: (id: string) => get<JobDetail>(`/api/admin/jobs/${encodeURIComponent(id)}`),
    cancelJob: (id: string) => post<Job>(`/api/admin/jobs/${encodeURIComponent(id)}/cancel`),
  },
};

export type Api = typeof api;
