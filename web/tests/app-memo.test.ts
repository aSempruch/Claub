// The app's derived lists (the Tree, Home's, the topic's and the conversation's rows) are rebuilt only
// when what they come from changes: never for a streamed reply delta, a key press or a toast.
import { describe, expect, it } from "vitest";
import { NoPersistence } from "../src/data/db.ts";
import { App } from "../src/ui/app.ts";
import { conversation, message, syncResponse } from "./fixtures.ts";

function started(): App {
  const app = new App(new NoPersistence());
  app.store.bootstrap(syncResponse({
    conversations: [conversation("c1", "main", { seq: 40, run: "running", turn_id: "t1", live: true })],
  }));
  app.store.mergeMessages("c1", [message("m1", "c1", 1)], false);
  app.convId = "c1";
  app.topicId = "main";
  return app;
}

describe("app memos", () => {
  it("builds the tree and the rows once across many reply deltas, key presses and toasts", () => {
    const app = started();
    const tree = app.tree, home = app.homeRows(), topic = app.topicRows(), conv = app.convRows();
    const trees = new Set([tree]), homes = new Set([home]), convs = new Set([conv]);
    app.store.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "t1", text: "a" });
    const firstText = app.convRows();
    convs.add(firstText);
    for (let i = 0; i < 200; i++) {
      app.store.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "t1", text: "more " });
      app.keys.press("j");
      app.say(`toast ${i}`);
      trees.add(app.tree);
      homes.add(app.homeRows());
      convs.add(app.convRows());
      expect(app.topicRows()).toBe(topic);
    }
    expect(trees.size).toBe(1);
    expect(homes.size).toBe(1);
    // Once for the reply starting (steered messages of the turn depend on it), never per delta.
    expect(convs.size).toBe(2);
    expect(app.store.liveTurn("c1")!.text.length).toBe(1 + 200 * 5);
  });

  it("rebuilds when the server's data changes", () => {
    const app = started();
    const tree = app.tree, home = app.homeRows(), conv = app.convRows();
    app.store.applyFeed({ type: "conversation", seq: 900, conversation: conversation("c2", "main", { seq: 900, title: "New one" }) });
    expect(app.tree).not.toBe(tree);
    expect(app.homeRows()).not.toBe(home);
    expect(app.homeRows().some((r) => r.kind === "conv" && r.conv.id === "c2")).toBe(true);
    app.store.applyFeed({ type: "message", seq: 901, message: message("m2", "c1", 2, { seq: 901 }) });
    expect(app.convRows()).not.toBe(conv);
    expect(app.convRows().map((r) => r.key)).toEqual(["m:m1", "m:m2"]);
  });

  it("rebuilds the rows for UI state they depend on (folds, show closed, the open conversation)", () => {
    const app = started();
    const home = app.homeRows();
    app.setFold("main", true);
    const folded = app.homeRows();
    expect(folded).not.toBe(home);
    app.setFold("main", false);
    expect(app.homeRows()).not.toBe(folded);
    const topic = app.topicRows();
    app.saved.showClosed = !app.saved.showClosed;
    expect(app.topicRows()).not.toBe(topic);
    const conv = app.convRows();
    app.convId = "draft:main";
    expect(app.convRows()).not.toBe(conv);
    expect(app.convRows()).toEqual([]);
  });

  it("adds an outgoing message to the conversation's rows", () => {
    const app = started();
    const before = app.convRows();
    app.store.enqueue({ client_id: "k1", kind: "message", conversation_id: "c1", topic_id: null, text: "hi", created_at: 1, state: "pending", error: null });
    expect(app.convRows()).not.toBe(before);
    expect(app.convRows().map((r) => r.key)).toEqual(["m:m1", "o:k1"]);
  });
});
