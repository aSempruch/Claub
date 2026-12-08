import { describe, expect, it } from "vitest";
import type { SecretRequest } from "@protocol";
import { Api, ApiError, NetworkError } from "../src/data/api.ts";
import { NoPersistence, type Persistence } from "../src/data/db.ts";
import { Store } from "../src/data/store.ts";
import { Sync } from "../src/data/sync.ts";
import { answerFailure, expiresIn, pendingSecrets, secretOf, valueProblem } from "../src/model/secret.ts";
import { message } from "./fixtures.ts";

const request = (extra: Partial<SecretRequest> = {}): SecretRequest =>
  ({ id: "sec_1", label: "GitHub token", reason: "To push the release", state: "pending", expires_at: 2000, ...extra });
const notice = (secret: SecretRequest | null) =>
  message("m1", "c1", 1, { role: "notice", kind: "secret", text: "🔒 Asks for: GitHub token", secret });

describe("a secret request's card", () => {
  it("waits while pending and its time is not up", () => {
    expect(secretOf(notice(request()), 1999)?.state).toBe("pending");
    expect(secretOf(notice(request()), 2000)?.state).toBe("expired");
  });

  it("takes the server's word once it is closed, and an answer's until then", () => {
    expect(secretOf(notice(request({ state: "provided" })), 1500)?.state).toBe("provided");
    expect(secretOf(notice(request({ state: "cancelled" })), 1500, "provided")?.state).toBe("cancelled");
    expect(secretOf(notice(request()), 1500, "skipped")?.state).toBe("skipped");
  });

  it("is a plain notice when the message carries no request", () => {
    expect(secretOf(notice(null), 1500)).toBeNull();
  });

  it("docks the requests still waiting, oldest first", () => {
    const ask = (id: string, order: number, extra: Partial<SecretRequest> = {}) =>
      message(id, "c1", order, { role: "notice", kind: "secret", text: id, secret: request({ id: "sec_" + id, ...extra }) });
    const list = [
      message("hello", "c1", 1),
      ask("late", 9, { expires_at: 3000 }),
      ask("done", 2, { state: "provided" }),
      ask("first", 3),
      ask("gone", 4, { expires_at: 1500 }),
      ask("mine", 5),
      notice(null),
    ];
    expect(pendingSecrets(list, 1600).map((m) => m.id)).toEqual(["first", "mine", "late"]);
    // An answer from this page closes it before its message says so.
    expect(pendingSecrets(list, 1600, (id) => (id === "sec_mine" ? "skipped" : null)).map((m) => m.id)).toEqual(["first", "late"]);
    // Past the earlier ones' time, only the latest waits; past its own, none.
    expect(pendingSecrets(list, 2500).map((m) => m.id)).toEqual(["late"]);
    expect(pendingSecrets(list, 3000)).toEqual([]);
  });

  it("says how long is left", () => {
    expect(expiresIn(540)).toBe("expires in 9 min");
    expect(expiresIn(601)).toBe("expires in 10 min");
    expect(expiresIn(61)).toBe("expires in 1 min");
    expect(expiresIn(40)).toBe("expires in 40 s");
    expect(expiresIn(0)).toBe("expired");
  });

  it("refuses an empty or too long value before sending it", () => {
    expect(valueProblem("")).toMatch(/Skip/);
    expect(valueProblem("x".repeat(4096))).toBeNull();
    expect(valueProblem("x".repeat(4097))).toMatch(/4096/);
  });

  it("turns a refusal into the state the request is in", () => {
    expect(answerFailure(new ApiError(409, "secret_closed", "closed", { state: "expired" }))).toEqual({ closed: "expired", text: "No longer waiting: expired." });
    expect(answerFailure(new ApiError(409, "secret_closed", "closed", { state: "cancelled" })).closed).toBe("cancelled");
    expect(answerFailure(new ApiError(404, "not_found", "gone")).closed).toBe("cancelled");
    expect(answerFailure(new ApiError(400, "bad_request", "value must be 1 to 4096 characters"))).toEqual({ closed: null, text: "value must be 1 to 4096 characters" });
    expect(answerFailure(new NetworkError("down")).closed).toBeNull();
  });
});

describe("answering a secret request", () => {
  /** A store whose local copy records everything written to it, and a server that answers each POST. */
  function rig(answer: (body: any) => { status: number; body: unknown }) {
    const written: string[] = [];
    const recording: Persistence = Object.assign(new NoPersistence(), {
      put: (table: string, values: unknown[]) => { written.push(table + JSON.stringify(values)); },
      setMeta: (key: string, value: unknown) => { written.push(key + JSON.stringify(value)); },
    });
    const calls: { method: string; path: string; body: any }[] = [];
    const api = new Api("/app/v2", async (input, init = {}) => {
      const body = init.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ method: init.method ?? "GET", path: new URL(input, "http://x").pathname, body });
      const r = answer(body);
      return new Response(JSON.stringify(r.body), { status: r.status, headers: { "Content-Type": "application/json" } });
    });
    const store = new Store(recording);
    const sync = new Sync(store, api, { socket: () => { throw new Error("no socket"); }, setTimer: () => undefined, clearTimer: () => undefined });
    return { store, sync, calls, written };
  }

  it("posts the value once and keeps it nowhere", async () => {
    const r = rig((body) => ({ status: 200, body: { secret: request({ state: body.value === null ? "skipped" : "provided" }) } }));
    const got = await r.sync.answerSecret("sec_1", "hunter2-very-secret");
    expect(got.state).toBe("provided");
    expect(r.calls).toEqual([{ method: "POST", path: "/app/v2/secrets/sec_1", body: { value: "hunter2-very-secret" } }]);
    expect(r.store.outbox).toEqual([]);
    expect(r.store.drafts.size).toBe(0);
    expect(r.written.join("\n")).not.toContain("hunter2");
  });

  it("skips with null", async () => {
    const r = rig(() => ({ status: 200, body: { secret: request({ state: "skipped" }) } }));
    expect((await r.sync.answerSecret("sec_1", null)).state).toBe("skipped");
    expect(r.calls[0].body).toEqual({ value: null });
  });

  it("fails with the server's reason when the request is closed", async () => {
    const r = rig(() => ({ status: 409, body: { error: "secret_closed", message: "no longer waiting", details: { state: "expired" } } }));
    const e = await r.sync.answerSecret("sec_1", "x").catch((e) => e);
    expect(e).toBeInstanceOf(ApiError);
    expect(answerFailure(e).closed).toBe("expired");
  });
});
