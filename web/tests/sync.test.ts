import { describe, expect, it } from "vitest";
import { Api } from "../src/data/api.ts";
import { Outbox } from "../src/data/outbox.ts";
import { Requests } from "../src/data/requests.ts";
import { Store } from "../src/data/store.ts";
import { SOCKET_ACK_MS, SOCKET_OPEN_MS, SOCKET_QUIET_MS, Sync, backoffDelay, type SocketLike } from "../src/data/sync.ts";
import { conversation, message, nextSeq, syncResponse, topic } from "./fixtures.ts";

type Handler = (url: URL, init: RequestInit) => { status?: number; body?: unknown } | "down" | "hang";

/** A server made of one function, a socket that records what it is given, and timers run by hand. */
function rig(handler: Handler, apiOpts: { timeoutMs?: number } = {}, clock = { now: 0 }) {
  const calls: { method: string; path: string; query: Record<string, string>; body: any }[] = [];
  const api = new Api("/app/v2", async (input, init = {}) => {
    const url = new URL(input, "http://x");
    calls.push({ method: init.method ?? "GET", path: url.pathname.replace("/app/v2", ""), query: Object.fromEntries(url.searchParams), body: init.body ? JSON.parse(String(init.body)) : undefined });
    const r = handler(url, init);
    if (r === "down") throw new TypeError("fetch failed");
    if (r === "hang") return new Promise<Response>(() => undefined); // a half-open connection: no answer, no error
    return new Response(r.body === undefined ? null : JSON.stringify(r.body), { status: r.status ?? 200 });
  }, apiOpts);
  const sockets: (SocketLike & { url: string; sent: string[] })[] = [];
  const timers: (() => void)[] = [];
  const delays: number[] = [];
  const store = new Store();
  const outbox = new Outbox(store, api, {
    backoff: () => 1,
    setTimer: (fn, ms) => { timers.push(fn); delays.push(ms); },
    clearTimer: () => undefined,
  });
  const requests = new Requests(store, api);
  const sync = new Sync(store, api, {
    socket: (url) => {
      const s = { url, sent: [] as string[], readyState: 1, onopen: null, onmessage: null, onclose: null, onerror: null, send(d: string) { this.sent.push(d); }, close() { this.readyState = 3; } };
      sockets.push(s);
      return s;
    },
    backoff: () => 1,
    setTimer: (fn, ms) => { timers.push(fn); delays.push(ms); },
    clearTimer: () => undefined,
    now: () => clock.now,
    onOnline: () => void outbox.flush(),
  });
  const frame = (f: unknown) => sockets[sockets.length - 1].onmessage!({ data: JSON.stringify(f) });
  const tick = async () => {
    const run = timers.splice(0);
    for (const fn of run) fn();
    await settle();
  };
  return { store, sync, outbox, requests, calls, sockets, frame, tick, delays, clock };
}
const settle = () => new Promise((r) => setTimeout(r, 5));
const hello = { type: "hello", seq: 50, now: 1000, protocol: { major: 2, minor: 0 }, resync: false, push: { fcm: "ok", webpush: "ok" } };
const err = (status: number, error: string) => ({ status, body: { error, message: error } });

describe("sync", () => {
  it("bootstraps from /sync, then opens the socket at the cursor", async () => {
    const r = rig((url) => (url.pathname.endsWith("/sync") ? { body: syncResponse() } : err(404, "not_found")));
    await r.sync.start();
    expect(r.store.ready).toBe(true);
    expect(r.sockets[0].url).toContain("/app/v2/events?after=50");
    expect(r.store.conn).toBe("connecting");
    r.frame(hello);
    r.frame({ type: "caught_up", seq: 50 });
    expect(r.store.conn).toBe("online");
    const t = topic("main", "root", { title: "Live rename" });
    r.frame({ type: "topic", seq: t.seq, topic: t });
    expect(r.store.topics.get("main")!.title).toBe("Live rename");
    expect(r.store.seq).toBe(t.seq);
    r.frame({ type: "from_the_future", seq: t.seq + 1 }); // an unknown frame is ignored; its seq moves the cursor
    expect(r.store.conn).toBe("online");
    expect(r.store.seq).toBe(t.seq + 1);
    r.frame({ type: "from_the_future" }); // one without a seq leaves the cursor
    expect(r.store.seq).toBe(t.seq + 1);
    r.frame({ seq: t.seq + 5 }); // one without a type (wire_type null) still carries its seq
    expect(r.store.seq).toBe(t.seq + 5);
  });

  it("catches up from the change feed when it has a cursor, page by page", async () => {
    const pages = [
      { items: [{ type: "topic", seq: 61, topic: topic("a", "root", { seq: 61 }) }], seq: 61, more: true },
      { items: [{ type: "topic", seq: 62, topic: topic("b", "root", { seq: 62 }) }], seq: 70, more: false },
    ];
    const r = rig((url) => (url.pathname.endsWith("/changes") ? { body: pages.shift() } : err(404, "not_found")));
    r.store.bootstrap(syncResponse());
    await r.sync.connect();
    expect(r.calls.map((c) => c.path + "?" + c.query.after)).toEqual(["/changes?50", "/changes?61"]);
    expect(r.store.topics.has("a") && r.store.topics.has("b")).toBe(true);
    expect(r.sockets[0].url).toContain("after=70");
  });

  it("bootstraps again when the cursor cannot be served (410, or hello with resync)", async () => {
    let gone = true;
    const r = rig((url) => {
      if (url.pathname.endsWith("/changes")) return gone ? err(410, "resync_required") : { body: { items: [], seq: 500, more: false } };
      return { body: syncResponse({ seq: 500, topics: [topic("root", null), topic("fresh", "root")] }) };
    });
    r.store.bootstrap(syncResponse());
    r.store.mergeMessages("c1", [message("m1", "c1", 1)], false);
    await r.sync.connect();
    expect(r.store.seq).toBe(500);
    expect(r.store.topics.has("main")).toBe(false);
    expect(r.store.messages.size).toBe(0);
    gone = false;
    r.frame({ ...hello, resync: true });
    await settle();
    expect(r.calls.filter((c) => c.path === "/sync")).toHaveLength(2);
    expect(r.sockets).toHaveLength(2);
  });

  it("goes offline when nothing answers and comes back by itself", async () => {
    let up = false;
    const r = rig((url) => (!up ? "down" : url.pathname.endsWith("/sync") ? { body: syncResponse() } : { body: { items: [], seq: 50, more: false } }));
    await r.sync.start();
    expect(r.store.conn).toBe("offline");
    up = true;
    await r.tick();
    expect(r.store.ready).toBe(true);
    r.frame(hello);
    r.frame({ type: "caught_up", seq: 50 });
    expect(r.store.conn).toBe("online");
    r.sockets[0].onclose!({});
    expect(r.store.conn).toBe("offline");
    await r.tick();
    expect(r.sockets).toHaveLength(2);
  });

  it("a request with no answer times out: the catch-up gives up, goes offline and retries", async () => {
    let hang = true;
    const r = rig((url) => (hang ? "hang" : url.pathname.endsWith("/changes") ? { body: { items: [], seq: 50, more: false } } : { body: syncResponse() }), { timeoutMs: 20 });
    r.store.bootstrap(syncResponse());
    await r.sync.connect();
    expect(r.store.conn).toBe("offline");
    hang = false;
    r.sync.reconnect(); // not held back by the request that never answered
    await settle();
    expect(r.sockets).toHaveLength(1);
  });

  it("a send with no answer times out, is kept pending and is sent again", async () => {
    let attempts = 0;
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: syncResponse() };
      attempts++;
      if (attempts === 1) return "hang";
      const body = JSON.parse(String(init.body));
      return { status: 201, body: { message: message("m7", "c1", 7, { role: "user", text: "hello", client_id: body.client_id }), disposition: "started", turn_id: "u1" } };
    }, { timeoutMs: 20 });
    r.store.bootstrap(syncResponse());
    r.store.mergeMessages("c1", [], false);
    r.outbox.send("c1", "hello");
    await new Promise((done) => setTimeout(done, 40));
    expect(r.store.outbox[0]?.state).toBe("pending");
    await r.tick(); // the outbox's retry: not held back by the request that never answered
    expect(attempts).toBe(2);
    expect(r.store.outbox).toHaveLength(0);
  });

  describe("the socket's liveness", () => {
    const feed = (url: URL): { body: unknown } => (url.pathname.endsWith("/changes") ? { body: { items: [], seq: 50, more: false } } : { body: syncResponse() });
    const online = async () => {
      const r = rig(feed);
      await r.sync.start();
      r.frame(hello);
      r.frame({ type: "caught_up", seq: 50 });
      return r;
    };
    const presence = { device_id: "d", conversation_id: null, visible: true, active: false };

    it("replaces a socket that does not answer a presence frame", async () => {
      const r = await online();
      r.sync.setPresence(presence);
      expect(r.delays).toContain(SOCKET_ACK_MS);
      await r.tick();
      expect(r.sockets[0].readyState).toBe(3);
      expect(r.sockets).toHaveLength(2);
      expect(r.sockets[1].url).toContain("after=50");
    });

    it("keeps a socket that answers", async () => {
      const r = await online();
      r.sync.setPresence(presence);
      r.frame({ type: "presence_ack" });
      await r.tick();
      expect(r.sockets).toHaveLength(1);
      expect(r.store.conn).toBe("online");
    });

    it("replaces a socket that never says hello", async () => {
      const r = rig(feed);
      await r.sync.start();
      expect(r.delays).toContain(SOCKET_OPEN_MS);
      await r.tick();
      expect(r.sockets).toHaveLength(2);
    });

    it("coming back, asks a socket that has been quiet a while, and only then", async () => {
      const r = await online();
      r.sync.setPresence(presence);
      r.frame({ type: "presence_ack" });
      await r.tick();
      const sent = () => r.sockets[0].sent.length;
      const before = sent();
      r.clock.now += SOCKET_QUIET_MS - 1;
      r.sync.reconnect();
      expect(sent()).toBe(before); // heard from recently: nothing asked
      r.clock.now += 1;
      r.sync.reconnect();
      expect(sent()).toBe(before + 1);
      expect(JSON.parse(r.sockets[0].sent[before]).type).toBe("presence");
      await r.tick(); // no answer: replaced
      expect(r.sockets).toHaveLength(2);
    });
  });

  it("spreads the reconnect backoff (jitter) and caps it at 30 s", () => {
    expect(backoffDelay(0, () => 0)).toBe(0.5);
    expect(backoffDelay(0, () => 1)).toBe(1);
    expect(backoffDelay(3, () => 0.5)).toBe(6);
    expect(backoffDelay(10, () => 1)).toBe(30);
    expect(backoffDelay(10, () => 0)).toBe(15);
  });

  it("says so when the session ended (401) or the build is too old (426)", async () => {
    const a = rig(() => err(401, "unauthorized"));
    await a.sync.start();
    expect(a.store.conn).toBe("signed_out");
    const b = rig(() => err(426, "client_too_old"));
    await b.sync.start();
    expect(b.store.conn).toBe("too_old");
  });

  it("repeats a send with the same client id until the server answers, and shows it once", async () => {
    let attempts = 0;
    const stored = () => message("m7", "c1", 7, { role: "user", text: "hello", client_id: r.calls.find((c) => c.method === "POST")!.body.client_id });
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: syncResponse() };
      attempts++;
      if (attempts === 1) return "down";           // the request never arrived
      if (attempts === 2) return err(503, "unavailable");
      return { status: attempts === 3 ? 201 : 200, body: { message: stored(), disposition: "started", turn_id: "u1" } };
    });
    r.store.bootstrap(syncResponse());
    r.store.mergeMessages("c1", [], false);
    const id = r.outbox.send("c1", "hello");
    await settle();
    expect(r.store.outbox[0].state).toBe("pending");
    await r.tick();
    await r.tick();
    const posts = r.calls.filter((c) => c.method === "POST");
    expect(posts).toHaveLength(3);
    expect(new Set(posts.map((p) => p.body.client_id))).toEqual(new Set([id]));
    expect(r.store.outbox).toHaveLength(0);
    // the feed delivers the same message again: still one row
    const m = stored();
    r.store.applyFeed({ type: "message", seq: m.seq, message: m });
    expect(r.store.messages.get("c1")!.filter((x) => x.client_id === id)).toHaveLength(1);
  });

  it("sends the uploads a message names by id, kept with it in the outbox", async () => {
    const r = rig((url, init) => {
      const body = JSON.parse(String(init.body));
      return { status: 201, body: { message: message("m9", "c1", 9, { role: "user", client_id: body.client_id, text: "", attachments: [{ id: "f1", name: "a.png", mime: "image/png", size: 3 }] }), disposition: "started", turn_id: "u1" } };
    });
    r.store.bootstrap(syncResponse());
    r.store.mergeMessages("c1", [], false);
    r.outbox.send("c1", "", [{ id: "f1", name: "a.png", mime: "image/png", size: 3 }]);
    expect(r.store.outbox[0].attachments!.map((a) => a.id)).toEqual(["f1"]);
    await settle();
    const post = r.calls.find((c) => c.method === "POST")!;
    expect(post.path).toBe("/conversations/c1/messages");
    expect(post.body.attachments).toEqual(["f1"]);
    expect(r.store.outbox).toHaveLength(0);
  });

  it("keeps a refused send as failed, to retry or discard, and goes on with the rest", async () => {
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: syncResponse() };
      const body = JSON.parse(String(init.body));
      if (body.text === "bad") return err(409, "closed");
      return { status: 201, body: { message: message("m" + nextSeq(), "c1", nextSeq(), { role: "user", text: body.text, client_id: body.client_id }), disposition: "started", turn_id: "u" } };
    });
    r.store.bootstrap(syncResponse());
    const bad = r.outbox.send("c1", "bad");
    r.outbox.send("c1", "good");
    await settle();
    expect(r.store.outbox.map((o) => [o.text, o.state])).toEqual([["bad", "failed"]]);
    expect(r.store.messages.get("c1")!.map((m) => m.text)).toEqual(["good"]);
    r.outbox.discardSend(bad);
    expect(r.store.outbox).toHaveLength(0);
  });

  it("starts a conversation once: the retry names the same client id, and later messages follow it", async () => {
    let n = 0;
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: syncResponse() };
      const body = JSON.parse(String(init.body));
      if (url.pathname.endsWith("/conversations")) {
        if (++n === 1) return "down";
        return { status: 201, body: { conversation: conversation("c9", "main"), message: message("m1", "c9", 1, { role: "user", client_id: body.client_id }), disposition: "started" } };
      }
      return { status: 201, body: { message: message("m2", "c9", 2, { role: "user", client_id: body.client_id }), disposition: "steered", turn_id: "u" } };
    });
    r.store.bootstrap(syncResponse());
    const first = r.outbox.startConversation("main", "first");
    await settle();
    r.outbox.send(`new:${first}`, "second"); // written before the conversation exists
    await r.tick();
    expect(r.store.created.get(first)).toBe("c9");
    expect(r.calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual(["/conversations", "/conversations", "/conversations/c9/messages"]);
    expect(r.store.messages.get("c9")!.map((m) => m.id)).toEqual(["m1", "m2"]);
    expect(r.store.outbox).toHaveLength(0);
  });

  it("startConversation sends start_dir and model_override only when given", async () => {
    let made = 0;
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: syncResponse() };
      const body = JSON.parse(String(init.body));
      made++;
      return { status: 201, body: { conversation: conversation(`c${made}`, "main"), message: message(`m${made}`, `c${made}`, made, { role: "user", client_id: body.client_id }), disposition: "started" } };
    });
    r.store.bootstrap(syncResponse());
    r.outbox.startConversation("main", "here", { startDir: "/srv/repo", model: "opus" });
    await settle();
    r.outbox.startConversation("main", "anywhere");
    await settle();
    const bodies = r.calls.filter((c) => c.method === "POST").map((c) => c.body);
    expect([bodies[0].start_dir, bodies[0].model_override]).toEqual(["/srv/repo", "opus"]);
    expect("start_dir" in bodies[1] || "model_override" in bodies[1]).toBe(false);
  });

  it("routes a message without a topic once: a lost answer is retried with the same client id and says where it went", async () => {
    const decided = { topic_id: "main", conversation_id: "c7", continued: false, reason: "about the week" };
    const stored: Record<string, unknown> = {};
    let n = 0;
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: syncResponse() };
      const body = JSON.parse(String(init.body));
      expect(url.pathname).toBe("/app/v2/route");
      expect(body.topic_id).toBeUndefined();
      const answer = { conversation: conversation("c7", "main", { seq: 7000 }), message: message("m1", "c7", 1, { role: "user", client_id: body.client_id, text: body.text }), disposition: "started", routed: decided };
      stored[body.client_id] = answer;
      if (++n === 1) return "down"; // stored, but the answer is lost
      return { status: 200, body: stored[body.client_id] };
    });
    r.store.bootstrap(syncResponse());
    const id = r.outbox.route("plan the week");
    await settle();
    expect(r.store.outbox.map((o) => [o.kind, o.state])).toEqual([["route", "pending"]]);
    // the stored message arrives by the feed before the retry: it is shown, and the send stays queued for its answer
    r.store.applyMessage(message("m1", "c7", 1, { role: "user", client_id: id, text: "plan the week" }));
    expect(r.store.created.get(id)).toBe("c7");
    expect(r.store.outgoingFor(`new:${id}`)).toHaveLength(0);
    expect(r.store.outbox).toHaveLength(1);
    await r.tick();
    expect(r.store.outbox).toHaveLength(0);
    expect(r.store.routed.get("c7")?.routed).toEqual(decided);
    const posts = r.calls.filter((c) => c.method === "POST");
    expect(posts.map((c) => c.path)).toEqual(["/route", "/route"]);
    expect(new Set(posts.map((c) => c.body.client_id)).size).toBe(1);
    expect(r.store.messages.get("c7")!.map((m) => m.id)).toEqual(["m1"]);
  });

  it("takes the server's clock from hello", async () => {
    const r = rig(() => ({ body: syncResponse({ now: 2000 }) }));
    await r.sync.start();
    r.frame({ ...hello, now: 5000 });
    expect(Math.round(r.store.serverNow() - Date.now() / 1000)).toBe(Math.round(5000 - Date.now() / 1000));
  });

  it("holds a read mark while offline and sends it when the socket has caught up", async () => {
    let up = false;
    const r = rig((url, init) => {
      if (init.method !== "POST") return { body: { items: [], seq: 50, more: false } };
      return up ? { body: conversation("c1", "main", { read_through: "m3", seq: 9999 }) } : "down";
    });
    r.store.bootstrap(syncResponse());
    await r.sync.connect();
    r.outbox.markRead("c1", "m3");
    await settle();
    expect(r.store.reads.get("c1")).toBe("m3");
    up = true;
    r.frame(hello);
    r.frame({ type: "caught_up", seq: 50 });
    await settle();
    expect(r.store.reads.size).toBe(0);
    expect(r.store.conversations.get("c1")!.read_through).toBe("m3");
    expect(r.calls.filter((c) => c.path === "/conversations/c1/read").map((c) => c.body)).toEqual([{ through: "m3" }, { through: "m3" }]);
  });

  it("opens a conversation with the newest page and pages back", async () => {
    const all = Array.from({ length: 120 }, (_, i) => message(`m${i + 1}`, "c1", i + 1));
    const r = rig((url) => {
      if (!url.pathname.endsWith("/messages")) return { body: syncResponse() };
      const before = url.searchParams.get("before");
      const end = before ? all.findIndex((m) => m.id === before) : all.length;
      const start = Math.max(0, end - 50);
      return { body: { messages: all.slice(start, end), has_before: start > 0, has_after: false } };
    });
    r.store.bootstrap(syncResponse());
    await r.requests.openConversation("c1");
    expect(r.store.messages.get("c1")).toHaveLength(50);
    expect(r.store.earlier.get("c1")).toBe("more");
    await r.requests.loadEarlier("c1");
    await r.requests.loadEarlier("c1");
    expect(r.store.messages.get("c1")!.map((m) => m.order)).toEqual(all.map((m) => m.order));
    expect(r.store.earlier.get("c1")).toBe("none");
  });

  it("sends presence when it changes and again once the socket has caught up", async () => {
    const r = rig(() => ({ body: syncResponse() }));
    await r.sync.start();
    r.sync.setPresence({ device_id: "d", conversation_id: "c1", visible: true, active: true });
    r.frame(hello);
    r.frame({ type: "caught_up", seq: 50 });
    expect(r.sockets[0].sent.map((s) => JSON.parse(s).type)).toEqual(["presence", "presence"]);
  });
});
