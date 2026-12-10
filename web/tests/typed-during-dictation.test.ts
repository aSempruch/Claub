// After Stop and send the box is back while Claub still transcribes the words. A message typed then
// went out first and, on a new conversation, started one of its own beside the dictated one
// (2026-12-09). It now waits for the dictated words and goes after them, into their conversation.
// Dictations queue (2026-12-10): a second one started meanwhile goes after the first, and a second
// one on a new conversation's box goes into the conversation the first starts.
// Mixing (2026-12-10): a dictation started on typed text sends that text first, and files picked
// before or while it listens go with it once uploaded.
import { describe, expect, it } from "vitest";
import type { Attachment } from "@protocol";
import { NoPersistence } from "../src/data/db.ts";
import { Dictations, type DictationAudio, type DictationsEnv, type DictationTarget } from "../src/dictate/dictations.ts";
import type { DictateSocket } from "../src/dictate/session.ts";
import { App } from "../src/ui/app.ts";
import { conversation, syncResponse } from "./fixtures.ts";

type Hooks = { dictationHooks(): Pick<DictationsEnv, "deliver" | "ended" | "stopped" | "ready" | "restore">; settle(): void };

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
  app.store.server!.capabilities = ["dictate"];
  app.store.server!.limits = { upload_bytes: 1e6, message_files: 10, message_bytes: 1e7 };
  app.sync.send = (id: string, text: string, files: Attachment[] = []) => {
    calls.push(`send ${id} ${text}` + (files.length ? ` [${files.map((f) => f.name).join(", ")}]` : ""));
    return `s${++n}`;
  };
  /** Uploads finish when the test says: `uploads[name](ok)`. */
  const uploads: Record<string, (ok: boolean) => void> = {};
  app.sync.api.upload = (_file: Blob, name: string) => new Promise<Attachment>((resolve, reject) => {
    uploads[name] = (ok) => (ok ? resolve({ id: `u-${name}`, name } as Attachment) : reject(new Error("refused")));
  });
  app.sync.startConversation = (topic: string, text: string) => { calls.push(`start ${topic} ${text}`); return `cl${++n}`; };
  const hooks = app as unknown as Hooks;
  const sockets: FakeSocket[] = [];
  app.dictations = new Dictations({
    audio: () => audio, url: () => "wss://x/dictate", resumable: () => true,
    ...hooks.dictationHooks(),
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
  /** Starts one into the box from the app, as the mic does; its socket comes back. */
  const listen = async (box: string, words: string) => {
    app.dictate(box);
    await Promise.resolve();
    const s = sockets[sockets.length - 1];
    s.open();
    s.text({ type: "partial", text: words });
    return (text: string | null) => s.text({ type: "final", text: text ?? "" });
  };
  const file = (name: string) => new File(["x"], name);
  /** Lets the uploads' promises settle. */
  const tick = () => new Promise((r) => setTimeout(r, 0));
  return { app, calls, dictate, hooks, listen, uploads, file, tick };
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

describe("a dictation on typed text", () => {
  it("takes the box's text (and its draft) as the start of the message", async () => {
    const { app, calls, listen } = started("c1");
    app.store.setDraft("c1", "pasted link https://x.y\t ");
    const finish = await listen("c1", "what is this");
    expect(app.store.drafts.get("c1")).toBeUndefined();
    expect(app.dictations.of("c1")?.state.text).toBe("pasted link https://x.y what is this");
    app.dictations.stop();
    expect(app.convRows().filter((r) => r.kind === "dictating").map((r) => (r.kind === "dictating" ? r.text : ""))).toEqual(["pasted link https://x.y what is this"]);
    finish("what is this one");
    expect(calls).toEqual(["send c1 pasted link https://x.y what is this one"]);
  });

  it("cancelled, gives the typed text back to the box", async () => {
    const { app, calls, listen } = started("c1");
    app.store.setDraft("c1", "typed");
    const before = app.draftsChanged;
    await listen("c1", "words");
    app.dictations.cancel();
    expect(app.store.drafts.get("c1")).toBe("typed");
    expect(app.draftsChanged).toBeGreaterThan(before);
    expect(calls).toEqual([]);
  });

  it("nothing heard, gives it back before what was typed since", async () => {
    const { app, calls, listen } = started("c1");
    app.store.setDraft("c1", "typed");
    const finish = await listen("c1", "");
    app.dictations.stop();
    app.store.setDraft("c1", "since");
    finish(null);
    expect(app.store.drafts.get("c1")).toBe("typed since");
    expect(calls).toEqual([]);
  });

  it("in Ask, is given back to the dialog", async () => {
    const { app, listen } = started("c1");
    app.dictate("ask", "asked");
    await Promise.resolve();
    app.dictations.cancel();
    expect(app.askTyped).toBe("asked");
    void listen;
  });
});

describe("files picked for a dictation", () => {
  it("before and while it listens go with it once uploaded; ones picked after Stop and send wait for the next message", async () => {
    const { app, calls, listen, uploads, file, tick } = started("c1");
    app.attaching.add("c1", [file("before.png")]);
    const finish = await listen("c1", "look");
    app.attaching.add("c1", [file("during.png"), file("dropped.png")]);
    app.attaching.remove("c1", app.attaching.of("c1").find((p) => p.name === "dropped.png")!.key);
    app.dictations.stop();
    app.attaching.add("c1", [file("after.png")]);
    finish("Look.");
    uploads["before.png"](true);
    await tick();
    expect(calls).toEqual([]); // one is still uploading: it waits
    expect(app.convRows().some((r) => r.kind === "dictating")).toBe(true);
    uploads["during.png"](true);
    await tick();
    expect(calls).toEqual(["send c1 Look. [before.png, during.png]"]);
    expect(app.attaching.of("c1").map((p) => p.name)).toEqual(["after.png"]);
    uploads["after.png"](true);
    await tick();
    expect(app.canSend("c1", "")).toBe(true);
    app.sendFromBox("next");
    expect(calls.at(-1)).toBe("send c1 next [after.png]");
  });

  it("a failed upload is left off and its chip stays", async () => {
    const { app, calls, listen, uploads, file, tick } = started("c1");
    const finish = await listen("c1", "here");
    app.attaching.add("c1", [file("good.png"), file("bad.png")]);
    app.dictations.stop();
    finish("Here.");
    uploads["good.png"](true);
    uploads["bad.png"](false);
    await tick();
    expect(calls).toEqual(["send c1 Here. [good.png]"]);
    expect(app.attaching.of("c1").map((p) => [p.name, p.state, p.owner])).toEqual([["bad.png", "failed", undefined]]);
  });

  it("a later dictation waits behind one whose files still upload", async () => {
    const { app, calls, listen, uploads, file, tick } = started("c1");
    app.attaching.add("c1", [file("slow.png")]);
    const first = await listen("c1", "one");
    app.dictations.stop();
    const second = await listen("c2", "two");
    app.dictations.stop();
    second("Two.");
    first("One.");
    expect(calls).toEqual([]);
    uploads["slow.png"](true);
    await tick();
    expect(calls).toEqual(["send c1 One. [slow.png]", "send c2 Two."]);
  });

  it("a typed send while it is transcribed leaves its files to it", async () => {
    const { app, calls, listen, uploads, file, tick } = started("c1");
    app.attaching.add("c1", [file("mine.png")]);
    const finish = await listen("c1", "words");
    app.dictations.stop();
    uploads["mine.png"](true);
    await tick();
    expect(app.canSend("c1", "")).toBe(false);
    app.sendFromBox("typed");
    finish("Words.");
    expect(calls).toEqual(["send c1 Words. [mine.png]", "send c1 typed"]);
  });
});
