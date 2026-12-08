import { describe, expect, it } from "vitest";
import { Api, ApiError, NetworkError, uploadTimeoutMs } from "../src/data/api.ts";

// Behind Cloudflare Access an expired session answers a fetch with a redirect to the login page (an opaque
// redirect, since redirects are not followed) or Access's own 403 page: both are "signed out" (401).
describe("api: an expired Access session", () => {
  const answering = (response: () => Response) => {
    const seen: RequestInit[] = [];
    const api = new Api("/app/v2", async (_input, init = {}) => {
      seen.push(init);
      return response();
    });
    return { api, seen };
  };
  const status = async (api: Api) => api.get("/sync", "SyncResponse").then(() => 200, (e) => (e instanceof ApiError ? `${e.status} ${e.code}` : e instanceof NetworkError ? "network" : String(e)));

  it("a redirect is signed out, and is not followed", async () => {
    const opaque = { type: "opaqueredirect", status: 0, ok: false, headers: new Headers() } as unknown as Response;
    const a = answering(() => opaque);
    expect(await status(a.api)).toBe("401 signed_out");
    expect(a.seen[0].redirect).toBe("manual");
    const b = answering(() => new Response(null, { status: 302, headers: { Location: "https://team.cloudflareaccess.com/cdn-cgi/access/login" } }));
    expect(await status(b.api)).toBe("401 signed_out");
  });

  it("Access's 403 page is signed out; Claub's own 403 (JSON) is not", async () => {
    expect(await status(answering(() => new Response("<html>Forbidden</html>", { status: 403, headers: { "Content-Type": "text/html" } })).api)).toBe("401 signed_out");
    const own = answering(() => new Response(JSON.stringify({ error: "forbidden_origin", message: "no" }), { status: 403, headers: { "Content-Type": "application/json" } }));
    expect(await status(own.api)).toBe("403 forbidden_origin");
  });

  it("a fetch that fails is still the network", async () => {
    const api = new Api("/app/v2", async () => { throw new TypeError("Load failed"); });
    expect(await status(api)).toBe("network");
  });
});

describe("api: timeouts", () => {
  const hanging = () => {
    const signals: (AbortSignal | null | undefined)[] = [];
    const api = new Api("/app/v2", (_input, init = {}) => {
      signals.push(init.signal);
      return new Promise<Response>(() => undefined);
    }, { timeoutMs: 20, uploadTimeoutMs: () => 60 });
    return { api, signals };
  };

  it("a request with no answer fails as the network after its limit, and is aborted", async () => {
    const { api, signals } = hanging();
    const started = Date.now();
    await expect(api.get("/sync", "SyncResponse")).rejects.toBeInstanceOf(NetworkError);
    expect(Date.now() - started).toBeLessThan(1000);
    expect(signals[0]?.aborted).toBe(true);
    await expect(api.text("GET", "/topics/t/instructions")).rejects.toBeInstanceOf(NetworkError);
  });

  it("an answer whose body never ends fails as the network too", async () => {
    const body = new ReadableStream({ start() { /* never enqueues, never closes */ } });
    const api = new Api("/app/v2", async () => new Response(body, { status: 200, headers: { "Content-Type": "application/json" } }), { timeoutMs: 20 });
    await expect(api.get("/sync", "SyncResponse")).rejects.toBeInstanceOf(NetworkError);
  });

  it("an upload has its own, longer limit, growing with the file", async () => {
    const { api } = hanging();
    const started = Date.now();
    await expect(api.upload(new Blob(["x"]), "x.txt")).rejects.toBeInstanceOf(NetworkError);
    expect(Date.now() - started).toBeGreaterThanOrEqual(55);
    expect(uploadTimeoutMs(0)).toBeGreaterThanOrEqual(120_000);
    expect(uploadTimeoutMs(100_000_000)).toBeGreaterThan(uploadTimeoutMs(1_000_000));
  });
});
