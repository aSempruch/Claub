import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/** The service worker's source, run with a `self` of ours: its listeners, what it shows, its windows. */
function worker(windows: { focused: number; messages: unknown[] }[] = []) {
  const listeners: Record<string, (event: any) => void> = {};
  const shown: { title: string; options: any }[] = [];
  const opened: string[] = [];
  const clients = windows.map((w) => ({
    focus: async () => { w.focused++; },
    postMessage: (m: unknown) => void w.messages.push(m),
  }));
  const self = {
    location: { origin: "https://claub.example.com" },
    addEventListener: (type: string, fn: (event: any) => void) => void (listeners[type] = fn),
    skipWaiting: async () => undefined,
    registration: { showNotification: async (title: string, options: any) => void shown.push({ title, options }) },
    clients: { claim: async () => undefined, matchAll: async () => clients, openWindow: async (url: string) => void opened.push(url) },
  };
  const source = readFileSync(fileURLToPath(new URL("../public/sw.js", import.meta.url)), "utf8");
  new Function("self", "caches", "fetch", source)(self, {}, async () => new Response());
  const dispatch = async (type: string, event: Record<string, unknown>) => {
    const waits: Promise<unknown>[] = [];
    listeners[type]({ ...event, waitUntil: (p: Promise<unknown>) => void waits.push(p) });
    await Promise.all(waits);
  };
  const push = (data: unknown) => dispatch("push", { data: data === undefined ? null : { json: () => data } });
  return { shown, opened, push, dispatch };
}

const MESSAGE = {
  type: "message", conversation_id: "c_1", topic_id: "t_2", message_id: "m_7", seq: "41", title: "Compare index funds",
  topic_path: "Investing › Roth IRA", topic_colors: "green,", topic_title: "Roth IRA", avatar_url: "", body: "VT is simplest.",
  level: "needs_you", silent: "0",
};

describe("the service worker's push handler", () => {
  it("shows a message under its conversation's title, with where it is and what was said", async () => {
    const w = worker();
    await w.push(MESSAGE);
    expect(w.shown).toHaveLength(1);
    expect(w.shown[0].title).toBe("Compare index funds");
    expect(w.shown[0].options.body).toBe("Investing › Roth IRA\nVT is simplest.");
    expect(w.shown[0].options.tag).toBe("c_1"); // a newer push for the conversation replaces this one
    expect(w.shown[0].options.renotify).toBe(true);
    expect(w.shown[0].options.data).toEqual({ conversation_id: "c_1", message_id: "m_7", reminder_id: null });
  });

  it("keeps a nagging reminder on screen and lets a bubble go", async () => {
    const w = worker();
    const reminder = { ...MESSAGE, type: "reminder", reminder_id: "r_1", body: "Stretch", one_off: "0" };
    await w.push({ ...reminder, step: "nag" });
    await w.push({ ...reminder, step: "bubble" });
    expect(w.shown.map((s) => s.options.requireInteraction)).toEqual([true, false]);
    expect(w.shown[0].options.data.reminder_id).toBe("r_1");
  });

  it("shows nothing for what it does not know, a silent message, or a push without data", async () => {
    const w = worker();
    await w.push({ type: "cancel", conversation_id: "c_1", through: "m_7" });
    await w.push({ type: "call", call_id: "call_1", conversation_id: "c_1" });
    await w.push({ ...MESSAGE, silent: "1" });
    await w.push({ type: "from_the_future", conversation_id: "c_1" });
    await w.push(undefined);
    await w.dispatch("push", { data: { json: () => { throw new Error("not JSON"); } } });
    expect(w.shown).toEqual([]);
  });
});

describe("the service worker's click handler", () => {
  const click = (w: ReturnType<typeof worker>, data: unknown) => {
    const notification = { closed: false, data, close() { this.closed = true; } };
    return w.dispatch("notificationclick", { notification }).then(() => notification);
  };

  it("focuses the app's window and tells it which conversation to open", async () => {
    const window = { focused: 0, messages: [] as unknown[] };
    const w = worker([window]);
    const n = await click(w, { conversation_id: "c_1" });
    expect(n.closed).toBe(true);
    expect(window.focused).toBe(1);
    expect(window.messages).toEqual([{ type: "claub-open", conversation_id: "c_1" }]);
    expect(w.opened).toEqual([]);
  });

  it("opens the conversation in a new window when the app is closed", async () => {
    const w = worker();
    await click(w, { conversation_id: "c_1" });
    expect(w.opened).toEqual(["/#/c/c_1"]);
  });
});
