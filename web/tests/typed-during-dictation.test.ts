// After Stop and send the box is back while Claub still transcribes the words. A message typed then
// went out first and, on a new conversation, started one of its own beside the dictated one
// (2026-12-09). It now waits for the dictated words and goes after them, into their conversation.
// Dictations queue (2026-12-10): a second one started meanwhile goes after the first, and a second
// one on a new conversation's box goes into the conversation the first starts.
import { describe, expect, it } from "vitest";
import { NoPersistence } from "../src/data/db.ts";
import { Dictations, type DictationAudio, type DictationTarget } from "../src/dictate/dictations.ts";
import type { DictateSocket } from "../src/dictate/session.ts";
import { App } from "../src/ui/app.ts";
import { conversation, syncResponse } from "./fixtures.ts";

type Hooks = { deliverDictation(t: DictationTarget, text: string): void; dictationEnded(t: DictationTarget): void; settle(): void };

class FakeSocket implements DictateSocket {
  binaryType = "blob";
  onopen: ((e: unknown) => void) | null = null;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  onclose: ((e: unknown) => void) | null = null;
  onerror: ((e: unknown) => void) | null = null;
  readyState = 0;
  send() {}
  close() { this.readyState = 3; }
  open() { this.readyState = 1; this.onopen?.({}); }
  text(o: unknown) { this.onmessage?.({ data: JSON.stringify(o) }); }
}

const audio: DictationAudio = { open: async () => undefined, start: () => undefined, close: () => undefined };

function started(convId: string) {
  const app = new App(new NoPersistence());
  app.store.bootstrap(syncResponse({ conversations: [conversation("c1", "main", { seq: 40 })] }));
  app.convId = convId;
  app.topicId = "main";
  const calls: string[] = [];
  let n = 0;
  app.sync.send = (id: string, text: string) => { calls.push(`send ${id} ${text}`); return `s${++n}`; };
  app.sync.startConversation = (topic: string, text: string) => { calls.push(`start ${topic} ${text}`); return `cl${++n}`; };
  const hooks = app as unknown as Hooks;
  const sockets: FakeSocket[] = [];
  app.dictations = new Dictations({
    audio: () => audio, url: () => "wss://x/dictate", resumable: () => true,
    deliver: (t, text) => hooks.deliverDictation(t, text), ended: (t) => hooks.dictationEnded(t),
    onNote: () => undefined, onChange: () => undefined,
    socket: () => { const s = new FakeSocket(); sockets.push(s); return s; },
  });
  /** Dictates into the box and taps Stop and send; its final comes with the returned function. */
  const dictate = async (target: DictationTarget, words: string) => {
    await app.dictations.start(target);
    const s = sockets[sockets.length - 1];
    s.open();
    s.text({ type: "partial", text: words });
    app.dictations.stop();
    return (text: string | null) => s.text({ type: "final", text: text ?? "" });
  };
  return { app, calls, dictate, hooks };
}

describe("a message typed while the dictation is transcribed", () => {
  it("goes after the dictated words in a conversation", async () => {
    const { app, calls, dictate } = started("c1");
    const finish = await dictate({ kind: "conversation", id: "c1" }, "spoken");
    app.sendFromBox("typed second");
    expect(calls).toEqual([]);
    expect(app.convRows().filter((r) => r.kind === "dictating").map((r) => r.key.slice(0, 2))).toEqual(["d:", "h:"]);
    finish("spoken first");
    expect(calls).toEqual(["send c1 spoken first", "send c1 typed second"]);
    expect(app.convRows().filter((r) => r.kind === "dictating")).toEqual([]);
  });

  it("goes into the new conversation the dictated words start, not a second one", async () => {
    const { app, calls, dictate, hooks } = started("draft:main");
    const finish = await dictate({ kind: "new", topicId: "main" }, "spoken");
    app.sendFromBox("typed second");
    finish("spoken first");
    expect(calls).toEqual(["start main spoken first"]);
    app.store.created.set("cl1", "c_new");
    app.convId = "c1"; // following the pane to it needs a browser
    hooks.settle();
    expect(calls).toEqual(["start main spoken first", "send c_new typed second"]);
  });

  it("starts the conversation itself when nothing was heard", async () => {
    const { app, calls, dictate } = started("draft:main");
    const finish = await dictate({ kind: "new", topicId: "main" }, "");
    app.sendFromBox("typed only");
    finish(null);
    expect(calls).toEqual(["start main typed only"]);
  });
});

describe("queued dictations", () => {
  it("go in the order they started, across conversations, a typed message between them", async () => {
    const { app, calls, dictate } = started("c1");
    const first = await dictate({ kind: "conversation", id: "c1" }, "one");
    app.sendFromBox("typed");
    const second = await dictate({ kind: "conversation", id: "c2" }, "two");
    const third = await dictate({ kind: "conversation", id: "c1" }, "three");
    third("Three.");
    second("Two.");
    expect(calls).toEqual([]);
    expect(app.convRows().filter((r) => r.kind === "dictating").map((r) => (r.kind === "dictating" ? r.text : ""))).toEqual(["one", "typed", "Three."]);
    first("One.");
    expect(calls).toEqual(["send c1 One.", "send c1 typed", "send c2 Two.", "send c1 Three."]);
  });

  it("on a new conversation's box, the later ones go into the conversation the first starts", async () => {
    const { calls, dictate, app, hooks } = started("draft:main");
    const first = await dictate({ kind: "new", topicId: "main" }, "one");
    const second = await dictate({ kind: "new", topicId: "main" }, "two");
    first("One.");
    second("Two.");
    expect(calls).toEqual(["start main One."]);
    app.store.created.set("cl1", "c_new");
    app.convId = "c1"; // following the pane to it needs a browser
    hooks.settle();
    expect(calls).toEqual(["start main One.", "send c_new Two."]);
  });
});
