import { describe, expect, it } from "vitest";
import { Api } from "../src/data/api.ts";
import { IOS_INSTALL, attentionWatcher, closeNotifications, deviceId, deviceName, dismissPushOffer, disablePush, enablePush, pushOffered, pushState, refreshPush, type PushEnv, type SubscriptionLike } from "../src/push.ts";

const KEY = "B" + "A".repeat(86); // 65 bytes, as an uncompressed P-256 point is
const settle = () => new Promise((r) => setTimeout(r, 5));

/** A browser: storage, a permission, one push subscription at most, and the notifications it shows. */
function browser(opts: { permission?: "default" | "granted" | "denied"; answer?: "granted" | "denied" | "default"; supported?: boolean; ios?: boolean; standalone?: boolean } = {}) {
  const stored = new Map<string, string>();
  const state = {
    permission: opts.permission ?? "default",
    asked: 0,
    subscription: null as (SubscriptionLike & { key: string }) | null,
    subscribed: [] as string[],
    unsubscribed: 0,
    notifications: [] as { tag: string; closed: boolean; close(): void }[],
  };
  let n = 0;
  const env: PushEnv = {
    storage: { getItem: (k) => stored.get(k) ?? null, setItem: (k, v) => void stored.set(k, v), removeItem: (k) => void stored.delete(k) },
    supported: opts.supported ?? true,
    ios: opts.ios ?? false,
    standalone: opts.standalone ?? false,
    permission: () => state.permission,
    requestPermission: async () => {
      state.asked++;
      if (state.permission === "default") state.permission = opts.answer ?? "granted";
      return state.permission;
    },
    registration: async () => ({
      pushManager: {
        getSubscription: async () => state.subscription,
        subscribe: async (options) => {
          const key = Buffer.from(options.applicationServerKey).toString("base64url");
          const endpoint = `https://fcm.googleapis.com/fcm/send/${++n}`;
          state.subscribed.push(key);
          state.subscription = {
            key, endpoint,
            toJSON: () => ({ endpoint, keys: { p256dh: "p256", auth: "auth" } }),
            unsubscribe: async () => { state.unsubscribed++; state.subscription = null; return true; },
          };
          return state.subscription;
        },
      },
      getNotifications: async (filter) => state.notifications.filter((x) => !x.closed && (!filter?.tag || x.tag === filter.tag)),
    }),
    userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    uuid: () => "11111111-2222-4333-8444-555555555555",
  };
  const notify = (tag: string) => {
    const x = { tag, closed: false, close() { this.closed = true; } };
    state.notifications.push(x);
    return x;
  };
  return { env, state, stored, notify };
}

/** A server that keeps devices and has a Web Push key. */
function server(key = KEY) {
  const s = { key, devices: new Map<string, any>(), calls: [] as string[] };
  const api = new Api("/app/v2", async (input, init = {}) => {
    const url = new URL(input, "http://x");
    const path = url.pathname.replace("/app/v2", "");
    const method = init.method ?? "GET";
    s.calls.push(`${method} ${path}`);
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    if (method === "GET" && path === "/push/webpush-key") return json({ key: s.key });
    const m = /^\/devices\/(.+)$/.exec(path);
    if (m && method === "PUT") {
      const body = JSON.parse(String(init.body));
      s.devices.set(m[1], body);
      return json({ id: m[1], kind: body.kind, name: body.name, client: "web/test", capabilities: body.capabilities, actor: "alan@web", last_seen_at: 1, push: "ok" });
    }
    if (m && method === "DELETE") {
      s.devices.delete(m[1]);
      return new Response(null, { status: 204 });
    }
    return json({ error: "not_found", message: "no" }, 404);
  });
  return { api, s };
}

const CAPS = ["route", "webpush"];

describe("push: what Settings says", () => {
  it("names why it cannot be turned on, and offers it when it can", () => {
    expect(pushState(CAPS, browser({ supported: false }).env)).toEqual({ text: "This browser has no Web Push.", on: false, canEnable: false });
    expect(pushState(null, browser().env).canEnable).toBe(false);
    expect(pushState(["route"], browser().env)).toEqual({ text: "This server has no Web Push.", on: false, canEnable: false });
    expect(pushState(CAPS, browser({ permission: "denied" }).env)).toEqual({ text: "Blocked in the browser's site settings.", on: false, canEnable: false });
    expect(pushState(CAPS, browser().env)).toEqual({ text: "Off.", on: false, canEnable: true });
    // Permission alone is not "on": the browser must be registered.
    expect(pushState(CAPS, browser({ permission: "granted" }).env)).toEqual({ text: "Off.", on: false, canEnable: true });
  });

  it("on an iPhone: Safari's tab says to add Claub to the Home Screen; the installed app can turn them on", () => {
    // Safari in a tab: iOS gives it no PushManager, and the way is the Home Screen, not a switch
    expect(pushState(CAPS, browser({ ios: true, supported: false }).env)).toEqual({ text: IOS_INSTALL, on: false, canEnable: false });
    expect(IOS_INSTALL).toContain("Add to Home Screen");
    // installed, but iOS before 16.4 has no Web Push
    expect(pushState(CAPS, browser({ ios: true, standalone: true, supported: false }).env).text).toBe("Needs iOS 16.4 or later.");
    expect(pushState(CAPS, browser({ ios: true, standalone: true }).env)).toEqual({ text: "Off.", on: false, canEnable: true });
  });

  it("Home offers notifications only in the installed app, until they are on or the offer is dismissed", async () => {
    expect(pushOffered(CAPS, browser().env)).toBe(false); // a browser tab: Settings has the switch
    expect(pushOffered(CAPS, browser({ ios: true, supported: false }).env)).toBe(false);
    const b = browser({ ios: true, standalone: true });
    expect(pushOffered(["route"], b.env)).toBe(false);
    expect(pushOffered(CAPS, b.env)).toBe(true);
    const { api } = server();
    expect(await enablePush(api, b.env)).toBe(true);
    expect(pushOffered(CAPS, b.env)).toBe(false);
    const later = browser({ ios: true, standalone: true });
    dismissPushOffer(later.env);
    expect(pushOffered(CAPS, later.env)).toBe(false);
    expect(pushState(CAPS, later.env).canEnable).toBe(true);
    // said no: iOS will not ask again, so neither does Home
    const no = browser({ ios: true, standalone: true, answer: "denied" });
    expect(await enablePush(api, no.env)).toBe(false);
    expect(pushOffered(CAPS, no.env)).toBe(false);
  });

  it("names the browser and keeps one device id", () => {
    const b = browser();
    expect(deviceName(b.env.userAgent)).toBe("Chrome on macOS");
    expect(deviceName("Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0")).toBe("Firefox on Linux");
    expect(deviceName("")).toBe("Browser");
    // the Home Screen app on an iPhone has no "Safari/" in its user agent
    expect(deviceName("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148")).toBe("Safari on iOS");
    expect(deviceName("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/142.0 Mobile/15E148 Safari/604.1")).toBe("Chrome on iOS");
    expect(deviceId(b.env)).toBe(deviceId(b.env));
    expect(b.stored.get("claub.device")).toBe("11111111-2222-4333-8444-555555555555");
  });
});

describe("push: turning it on and off", () => {
  it("asks, subscribes with the server's key and registers this browser", async () => {
    const b = browser(), { api, s } = server();
    expect(await enablePush(api, b.env)).toBe(true);
    expect(b.state.asked).toBe(1);
    expect(b.state.subscribed).toEqual([KEY]);
    expect(s.devices.get(deviceId(b.env))).toEqual({
      kind: "webpush", subscription: { endpoint: "https://fcm.googleapis.com/fcm/send/1", keys: { p256dh: "p256", auth: "auth" } },
      name: "Chrome on macOS", capabilities: [],
    });
    expect(pushState(CAPS, b.env)).toEqual({ text: "On.", on: true, canEnable: false });
  });

  it("does nothing when Alan says no", async () => {
    const b = browser({ answer: "denied" }), { api, s } = server();
    expect(await enablePush(api, b.env)).toBe(false);
    expect(s.calls).toEqual([]);
    expect(b.state.subscription).toBeNull();
    expect(pushState(CAPS, b.env).on).toBe(false);
  });

  it("stays off when the server refuses the registration", async () => {
    const b = browser();
    const api = new Api("/app/v2", async (input) => new URL(input, "http://x").pathname.endsWith("/push/webpush-key")
      ? new Response(JSON.stringify({ key: KEY })) : new Response(JSON.stringify({ error: "unavailable", message: "no" }), { status: 503 }));
    await expect(enablePush(api, b.env)).rejects.toThrow();
    expect(pushState(CAPS, b.env).on).toBe(false);
  });

  it("unsubscribes and removes the device when it is turned off", async () => {
    const b = browser(), { api, s } = server();
    await enablePush(api, b.env);
    await disablePush(api, b.env);
    expect(b.state.unsubscribed).toBe(1);
    expect(s.devices.size).toBe(0);
    expect(pushState(CAPS, b.env)).toEqual({ text: "Off.", on: false, canEnable: true });
  });
});

describe("push: at start", () => {
  it("registers again with the same subscription", async () => {
    const b = browser(), { api, s } = server();
    await enablePush(api, b.env);
    s.devices.clear(); // the server lost it
    await refreshPush(api, CAPS, b.env);
    expect(b.state.subscribed).toHaveLength(1);
    expect(s.devices.get(deviceId(b.env)).subscription.endpoint).toBe("https://fcm.googleapis.com/fcm/send/1");
  });

  it("subscribes again when the server has another key", async () => {
    const b = browser(), { api, s } = server();
    await enablePush(api, b.env);
    s.key = "B" + "x".repeat(85) + "w";
    await refreshPush(api, CAPS, b.env);
    expect(b.state.unsubscribed).toBe(1);
    expect(b.state.subscribed).toEqual([KEY, s.key]);
    expect(s.devices.get(deviceId(b.env)).subscription.endpoint).toBe("https://fcm.googleapis.com/fcm/send/2");
  });

  it("leaves a browser that is off alone, and one without the capability", async () => {
    const off = browser({ permission: "granted" }), { api, s } = server();
    await refreshPush(api, CAPS, off.env);
    const on = browser();
    await enablePush(api, on.env);
    s.calls.length = 0;
    await refreshPush(api, ["route"], on.env);
    expect(s.calls).toEqual([]);
  });

  it("removes a browser whose permission was taken away", async () => {
    const b = browser(), { api, s } = server();
    await enablePush(api, b.env);
    b.state.permission = "denied";
    await refreshPush(api, CAPS, b.env);
    expect(s.devices.size).toBe(0);
    expect(pushState(CAPS, b.env).text).toBe("Blocked in the browser's site settings.");
  });
});

describe("push: a conversation read elsewhere", () => {
  it("closes this browser's notifications for a conversation that no longer needs attention", async () => {
    const b = browser(), { api } = server();
    await enablePush(api, b.env);
    const one = b.notify("c1"), two = b.notify("c2");
    const conversations = [{ id: "c1", attention: "needs_you" }, { id: "c2", attention: "unread" }];
    const watch = attentionWatcher(() => conversations, b.env);
    watch();
    conversations[0].attention = "none";
    watch();
    await settle();
    expect([one.closed, two.closed]).toEqual([true, false]);
    conversations.splice(1, 1); // it left the lists
    watch();
    await settle();
    expect(two.closed).toBe(true);
  });

  it("touches nothing while push is off", async () => {
    const b = browser({ permission: "granted" });
    const one = b.notify("c1");
    await closeNotifications("c1", b.env);
    expect(one.closed).toBe(false);
  });
});
