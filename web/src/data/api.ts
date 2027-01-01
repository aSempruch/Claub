// The REST side of app protocol v2. Every answer goes through the generated decode(), so unknown
// fields are dropped and unknown enum values fall back. The app handles no credential: in
// production a login in front (Authentik or Cloudflare Access) authenticates the origin, in development a proxy adds the token.
import { decode, type Types } from "@protocol";

declare const __CLIENT_BUILD__: string;

/** `X-Claub-Client`: this build's version. Not a bare number, so the server serves it and never compares it. */
export const CLIENT = `web/${typeof __CLIENT_BUILD__ === "string" ? __CLIENT_BUILD__ : "dev"}`;

/** A text resource (a topic's `TOPIC.md`) with its validator. */
export interface TextAnswer {
  text: string;
  etag: string | null;
  /** The server's cap in bytes when the text is already over it (`X-Claub-Over-Cap`), else null. */
  overCap: number | null;
}

/** The server answered with an error body (or a status that is not 2xx). */
export class ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown> | undefined;
  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
  /** Worth sending again unchanged: the server or the path to it failed, not the request. */
  get transient(): boolean {
    return this.status >= 500 || this.status === 401 || this.status === 408 || this.status === 429;
  }
}

/** The request never got an answer (offline, connection refused). */
export class NetworkError extends Error {}

export type Query = Record<string, string | number | boolean | null | undefined>;
export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

/**
 * How long an ordinary request may take, its answer's body included (ms). A connection left half open
 * by a network switch never answers and never fails; without a limit the outbox and the catch-up wait
 * on it until the page is reloaded.
 */
export const REQUEST_TIMEOUT_MS = 30_000;

/**
 * How long an upload may take (ms): two minutes, and as long again as the file takes at 20 KB/s. A
 * fetch reports no upload progress, so a stall cannot be told from a slow link; the limit is generous.
 */
export function uploadTimeoutMs(bytes: number): number {
  return 120_000 + bytes / 20;
}

export interface ApiOptions {
  timeoutMs?: number;
  uploadTimeoutMs?: (bytes: number) => number;
}

export interface Answer<T> {
  status: number;
  body: T;
}

export class Api {
  base: string;
  private fetchImpl: FetchLike;
  private timeoutMs: number;
  private uploadTimeoutMs: (bytes: number) => number;
  constructor(base = "/app/v2", fetchImpl: FetchLike = (input, init) => fetch(input, init), opts: ApiOptions = {}) {
    this.base = base;
    this.fetchImpl = fetchImpl;
    this.timeoutMs = opts.timeoutMs ?? REQUEST_TIMEOUT_MS;
    this.uploadTimeoutMs = opts.uploadTimeoutMs ?? uploadTimeoutMs;
  }

  /**
   * Runs *work* (the fetch and the reading of its body) for at most *ms*: then the request is aborted and
   * fails as the network (`NetworkError`), so whoever waits on it retries. The race does not rely on the
   * fetch honouring the signal.
   */
  private async within<T>(ms: number, work: (signal: AbortSignal) => Promise<T>): Promise<T> {
    const control = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const expired = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        reject(new NetworkError(`No answer in ${Math.round(ms / 1000)} s.`));
        control.abort();
      }, ms);
    });
    try {
      return await Promise.race([work(control.signal), expired]);
    } finally {
      clearTimeout(timer);
    }
  }

  /** `send`, with a failure to get any answer as a `NetworkError`. */
  private async exchange(input: string, init: RequestInit): Promise<Response> {
    try {
      return await this.send(input, init);
    } catch (e) {
      throw e instanceof ApiError ? e : new NetworkError(e instanceof Error ? e.message : String(e));
    }
  }

  /**
   * One request. Redirects are not followed: behind that login an expired session answers with a
   * redirect to its login (or its own 403 page), which a fetch cannot follow across origins; that is
   * "signed out" (401), and only a page load (`location.reload()`) lets Access sign Alan in again.
   */
  private async send(input: string, init: RequestInit): Promise<Response> {
    const response = await this.fetchImpl(input, { ...init, redirect: "manual" });
    const json = (response.headers?.get("Content-Type") ?? "").includes("json");
    if (response.type === "opaqueredirect" || (response.status >= 300 && response.status < 400) || (response.status === 403 && !json)) {
      throw new ApiError(401, "signed_out", "Signed out: sign in again.");
    }
    return response;
  }

  url(path: string, query?: Query): string {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries(query ?? {})) if (v !== null && v !== undefined) params.set(k, String(v));
    const q = params.toString();
    return this.base + path + (q ? "?" + q : "");
  }

  async request<K extends keyof Types>(
    method: string, path: string, name: K | null,
    opts: { query?: Query; body?: unknown; idempotencyKey?: string } = {},
  ): Promise<Answer<Types[K]>> {
    const headers: Record<string, string> = { "X-Claub-Client": CLIENT, Accept: "application/json" };
    if (opts.body !== undefined) headers["Content-Type"] = "application/json";
    if (opts.idempotencyKey) headers["Idempotency-Key"] = opts.idempotencyKey;
    const { response, parsed } = await this.within(this.timeoutMs, async (signal) => {
      const response = await this.exchange(this.url(path, opts.query), {
        method, headers, body: opts.body === undefined ? undefined : JSON.stringify(opts.body), signal,
      });
      let parsed: unknown = null;
      if (response.status !== 204) {
        try {
          parsed = await response.json();
        } catch {
          parsed = null;
        }
      }
      return { response, parsed };
    });
    if (!response.ok) {
      let code = "http_" + response.status;
      let message = `The server answered ${response.status}.`;
      let details: Record<string, unknown> | undefined;
      try {
        const err = decode("Error", parsed);
        code = err.error;
        message = err.message;
        details = err.details;
      } catch {
        // not an error body (a proxy's page, say): keep the status
      }
      throw new ApiError(response.status, code, message, details);
    }
    const body = name === null ? (undefined as unknown as Types[K]) : decode(name, parsed);
    return { status: response.status, body };
  }

  /** A text body (not JSON): GET, or PUT with `If-Match`. */
  async text(method: "GET" | "PUT", path: string, opts: { body?: string; ifMatch?: string | null } = {}): Promise<TextAnswer> {
    const headers: Record<string, string> = { "X-Claub-Client": CLIENT, Accept: "text/markdown, text/plain" };
    if (opts.body !== undefined) headers["Content-Type"] = "text/markdown; charset=utf-8";
    if (opts.ifMatch) headers["If-Match"] = opts.ifMatch;
    const { response, raw } = await this.within(this.timeoutMs, async (signal) => {
      const response = await this.exchange(this.url(path), { method, headers, body: opts.body, signal });
      return { response, raw: await response.text() };
    });
    if (!response.ok) {
      let code = "http_" + response.status, message = `The server answered ${response.status}.`;
      let details: Record<string, unknown> | undefined;
      try {
        const err = decode("Error", JSON.parse(raw));
        code = err.error;
        message = err.message;
        details = err.details;
      } catch {
        // not an error body
      }
      throw new ApiError(response.status, code, message, details);
    }
    const cap = Number(response.headers.get("X-Claub-Over-Cap"));
    return { text: raw, etag: response.headers.get("ETag"), overCap: Number.isFinite(cap) && cap > 0 ? cap : null };
  }

  /** `POST /uploads`: one file as a multipart `file` part; the server's `Attachment` (unclaimed until a message names its id). */
  async upload(file: Blob, name: string): Promise<Types["Attachment"]> {
    const form = new FormData();
    form.append("file", file, name);
    const { response, parsed } = await this.within(this.uploadTimeoutMs(file.size), async (signal) => {
      const response = await this.exchange(this.url("/uploads"), {
        method: "POST", headers: { "X-Claub-Client": CLIENT, Accept: "application/json" }, body: form, signal,
      });
      let parsed: unknown = null;
      try {
        parsed = await response.json();
      } catch {
        parsed = null;
      }
      return { response, parsed };
    });
    if (!response.ok) {
      let code = "http_" + response.status, message = `The server answered ${response.status}.`;
      try {
        const err = decode("Error", parsed);
        code = err.error;
        message = err.message;
      } catch {
        // not an error body
      }
      throw new ApiError(response.status, code, message);
    }
    return decode("Attachment", parsed);
  }

  async get<K extends keyof Types>(path: string, name: K, query?: Query): Promise<Types[K]> {
    return (await this.request("GET", path, name, { query })).body;
  }
  async post<K extends keyof Types>(path: string, name: K | null, body?: unknown, idempotencyKey?: string): Promise<Types[K]> {
    return (await this.request("POST", path, name, { body: body ?? {}, idempotencyKey })).body;
  }
}

export function uuid(): string {
  return crypto.randomUUID();
}
