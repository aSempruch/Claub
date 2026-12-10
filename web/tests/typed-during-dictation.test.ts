// After Stop and send the box is back while Claub still transcribes the words. A message typed then
// went out first and, on a new conversation, started one of its own beside the dictated one
// (2026-12-09). It now waits for the dictated words and goes after them, into their conversation.
import { describe, expect, it } from "vitest";
import { NoPersistence } from "../src/data/db.ts";
import type { DictationTarget } from "../src/dictate/dictations.ts";
import { App } from "../src/ui/app.ts";
import { conversation, syncResponse } from "./fixtures.ts";

type Hooks = { deliverDictation(t: DictationTarget, text: string): void; dictationEnded(t: DictationTarget): void; settle(): void };

function started(convId: string) {
  const app = new App(new NoPersistence());
  app.store.bootstrap(syncResponse({ conversations: [conversation("c1", "main", { seq: 40 })] }));
  app.convId = convId;
  app.topicId = "main";
  const calls: string[] = [];
  let n = 0;
  app.sync.send = (id: string, text: string) => { calls.push(`send ${id} ${text}`); return `s${++n}`; };
  app.sync.startConversation = (topic: string, text: string) => { calls.push(`start ${topic} ${text}`); return `cl${++n}`; };
  // The box's dictation is being transcribed (Stop and send was tapped).
  let transcribing = true;
  const of = app.dictations.of.bind(app.dictations);
  app.dictations.of = (key: string) => (transcribing && key === convId ? ({ key } as never) : of(key));
  const hooks = app as unknown as Hooks;
  const finish = (target: DictationTarget, text: string | null) => {
    transcribing = false;
    if (text) hooks.deliverDictation(target, text);
    hooks.dictationEnded(target);
  };
  return { app, calls, finish, hooks };
}

describe("a message typed while the dictation is transcribed", () => {
  it("goes after the dictated words in a conversation", () => {
    const { app, calls, finish } = started("c1");
    app.sendFromBox("typed second");
    expect(calls).toEqual([]);
    finish({ kind: "conversation", id: "c1" }, "spoken first");
    expect(calls).toEqual(["send c1 spoken first", "send c1 typed second"]);
  });

  it("goes into the new conversation the dictated words start, not a second one", () => {
    const { app, calls, finish, hooks } = started("draft:main");
    app.sendFromBox("typed second");
    finish({ kind: "new", topicId: "main" }, "spoken first");
    expect(calls).toEqual(["start main spoken first"]);
    app.store.created.set("cl1", "c_new");
    app.convId = "c1"; // following the pane to it needs a browser
    expect(app.store.created.get("cl1")).toBe("c_new");
    hooks.settle();
    expect(calls).toEqual(["start main spoken first", "send c_new typed second"]);
  });

  it("starts the conversation itself when nothing was heard", () => {
    const { app, calls, finish } = started("draft:main");
    app.sendFromBox("typed only");
    finish({ kind: "new", topicId: "main" }, null);
    expect(calls).toEqual(["start main typed only"]);
  });
});
