import "fake-indexeddb/auto";
import { describe, expect, it } from "vitest";
import { decode } from "@protocol";
import { Db } from "../src/data/db.ts";
import { Store } from "../src/data/store.ts";
import { conversation, message, syncResponse, topic } from "./fixtures.ts";

describe("store", () => {
  it("bootstraps and keeps the newest state of each resource", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    expect(s.ready).toBe(true);
    expect(s.seq).toBe(50);
    s.applyFeed({ type: "topic", seq: 900, topic: topic("main", "root", { title: "Renamed", seq: 900 }) });
    expect(s.topics.get("main")!.title).toBe("Renamed");
    // an older copy arriving late does not undo it
    s.applyFeed({ type: "topic", seq: 800, topic: topic("main", "root", { title: "Stale", seq: 800 }) });
    expect(s.topics.get("main")!.title).toBe("Renamed");
    // applying twice is safe
    s.applyFeed({ type: "topic", seq: 900, topic: topic("main", "root", { title: "Renamed", seq: 900 }) });
    expect(s.topics.size).toBe(2);
  });

  it("ignores item types it does not know", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    const before = s.version;
    s.applyFeed(decode("FeedItem", { type: "hologram", seq: 99, hologram: {} }));
    expect(s.version).toBe(before);
  });

  it("keeps a conversation's messages in order and drops deleted ones", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    s.mergeMessages("c1", [message("m2", "c1", 2), message("m1", "c1", 1)], false);
    s.applyMessage(message("m4", "c1", 4));
    s.applyMessage(message("m3", "c1", 3));
    expect(s.messages.get("c1")!.map((m) => m.id)).toEqual(["m1", "m2", "m3", "m4"]);
    s.applyMessage(message("m3", "c1", 3, { text: "edited", seq: 5000 }));
    expect(s.messages.get("c1")![2].text).toBe("edited");
    s.applyFeed({ type: "deleted", seq: 6000, kind: "message", id: "m2" });
    expect(s.messages.get("c1")!.map((m) => m.id)).toEqual(["m1", "m3", "m4"]);
    s.applyFeed({ type: "deleted", seq: 6001, kind: "conversation", id: "c1" });
    expect(s.conversations.has("c1")).toBe(false);
    expect(s.messages.has("c1")).toBe(false);
  });

  it("replaces a pending send with the stored message, whichever of response and feed is first", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    s.mergeMessages("c1", [], false);
    s.enqueue({ client_id: "k1", kind: "message", conversation_id: "c1", topic_id: null, text: "hi", created_at: 1, state: "pending", error: null });
    expect(s.outgoingFor("c1")).toHaveLength(1);
    const stored = message("m9", "c1", 9, { role: "user", client_id: "k1", text: "hi" });
    s.applyFeed({ type: "message", seq: stored.seq, message: stored });
    s.applyMessage(stored); // the response, after the feed
    expect(s.outgoingFor("c1")).toHaveLength(0);
    expect(s.messages.get("c1")!.filter((m) => m.client_id === "k1")).toHaveLength(1);
  });

  it("holds a running turn's activity and provisional reply until the turn is over", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    const item = (id: string) => ({ id, kind: "tool" as const, tool: "Read", server: null, label: "Read", detail: "x", changing: false, subagent: false, text: null, at: 1 });
    s.applyActivity({ type: "activity", conversation_id: "c1", turn_id: "u1", items: [item("a1")], reset: false });
    s.applyActivity({ type: "activity", conversation_id: "c1", turn_id: "u1", items: [item("a1"), item("a2")], reset: false });
    expect(s.live.get("c1")!.items.map((i) => i.id)).toEqual(["a1", "a2"]);
    s.applyActivity({ type: "activity", conversation_id: "c1", turn_id: "u1", items: [item("a7")], reset: true });
    expect(s.live.get("c1")!.items.map((i) => i.id)).toEqual(["a7"]);
    // 2.48: which calls have no result yet, the one under way first; a frame with no items only updates that
    s.applyActivity({ type: "activity", conversation_id: "c1", turn_id: "u1", items: [item("a8")], reset: false, running: ["a7", "a8"] });
    expect(s.live.get("c1")!.running).toEqual(["a7", "a8"]);
    s.applyActivity({ type: "activity", conversation_id: "c1", turn_id: "u1", items: [], reset: false, running: ["a8"] });
    expect(s.live.get("c1")!.items.map((i) => i.id)).toEqual(["a7", "a8"]);
    expect(s.live.get("c1")!.running).toEqual(["a8"]);
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "u1", text: "Hel" });
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "u1", text: "lo" });
    expect(s.live.get("c1")!.text).toBe("Hello");
    // 2.7: a step ends the text held (it was narration); what is written after it starts afresh
    s.applyActivity({ type: "activity", conversation_id: "c1", turn_id: "u1", items: [item("a9")], reset: false });
    expect(s.live.get("c1")!.text).toBe("");
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "u1", text: "Hello" });
    expect(s.live.get("c1")!.text).toBe("Hello");
    s.applyMessage(message("m5", "c1", 5, { turn_id: "u1" }));
    expect(s.live.get("c1")!.text).toBe("");
    s.applyConversation(conversation("c1", "main", { run: "idle", seq: 9000 }));
    expect(s.live.has("c1")).toBe(false);
  });

  it("keeps the reply as written when the turn ends before its stored message arrives", () => {
    let clock = 1000;
    const s = new Store(undefined, () => clock);
    s.bootstrap(syncResponse());
    s.applyConversation(conversation("c1", "main", { run: "running", turn_id: "u2", seq: 8000 }));
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "u2", text: "Half" });
    s.applyConversation(conversation("c1", "main", { run: "idle", seq: 8001 }));
    expect(s.liveTurn("c1")?.text).toBe("Half"); // still drawn: nothing replaced it yet
    s.applyMessage(message("m6", "c1", 6, { turn_id: "u2" }));
    expect(s.liveTurn("c1")).toBeUndefined();
    // a reply that never comes (stopped) is not drawn for ever
    s.applyConversation(conversation("c1", "main", { run: "running", turn_id: "u3", seq: 8002 }));
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "u3", text: "Never" });
    s.applyConversation(conversation("c1", "main", { run: "idle", seq: 8003 }));
    clock += 60;
    expect(s.liveTurn("c1")).toBeUndefined();
  });

  it("holds a local model's turn status until it is cleared (2.42)", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    s.applyConversation(conversation("c1", "main", { run: "running", turn_id: "u4", seq: 8100 }));
    s.applyTurnStatus({ type: "turn_status", conversation_id: "c1", turn_id: "u4", status: "Waking the PC", phase: "waking", progress: null });
    expect(s.liveTurn("c1")?.status).toEqual({ text: "Waking the PC", phase: "waking", progress: null });
    s.applyTurnStatus({ type: "turn_status", conversation_id: "c1", turn_id: "u4", status: "Reading the prompt · 1,000 of 4,000 tokens", phase: "prompt", progress: 0.25 });
    expect(s.liveTurn("c1")?.status?.progress).toBe(0.25);
    s.applyTurnStatus({ type: "turn_status", conversation_id: "c1", turn_id: "u4", status: null });
    expect(s.liveTurn("c1")?.status).toBeNull();
    // a clear for a turn the client never saw makes none
    s.applyTurnStatus({ type: "turn_status", conversation_id: "c2", turn_id: "u9", status: null });
    expect(s.live.has("c2")).toBe(false);
  });

  it("takes the server's clock from now, ahead or behind", () => {
    const s = new Store(undefined, () => 1000);
    s.bootstrap(syncResponse({ now: 4600 }));
    expect(s.serverNow()).toBe(4600);
    s.setClock(900);
    expect(s.serverNow()).toBe(900);
    s.applyMessage(message("m1", "c1", 1, { at: 9999 })); // a stamped time is not a clock
    expect(s.serverNow()).toBe(900);
  });

  it("moves the cursor past a feed item of a type it does not know", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    s.applyFeed({ type: "_unknown", wire_type: "folder", raw: { type: "folder", seq: 77 }, seq: 77 });
    expect(s.seq).toBe(77);
  });

  it("applies what a pin change answers: the list and every flipped pinned flag", () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    s.applyPins({ pins: { items: [{ kind: "conversation", id: "c1" }], seq: 60 }, topics: [], conversations: [conversation("c1", "main", { pinned: true, seq: 61 })] });
    expect(s.pins).toEqual([{ kind: "conversation", id: "c1" }]);
    expect(s.conversations.get("c1")!.pinned).toBe(true);
  });

  it("opens from the local copy: resources, cursor, outbox, drafts and read marks survive a reload", async () => {
    const db = new Db("t-" + Math.random());
    const s = new Store(db);
    s.bootstrap(syncResponse());
    s.applyMessage(message("m1", "c1", 1));
    s.applyMessage(message("m2", "c1", 2));
    s.enqueue({ client_id: "k1", kind: "message", conversation_id: "c1", topic_id: null, text: "queued", created_at: 1, state: "pending", error: null });
    s.setDraft("c1", "half a thought");
    s.wantRead("c1", "m2");
    s.applyFeed({ type: "pins", seq: 77, pins: { items: [{ kind: "topic", id: "main" }], seq: 77 } });
    s.setSeq(77);
    await db.idle();

    const again = new Store(new Db((db as unknown as { db: Promise<IDBDatabase> }) && (await (db as unknown as { db: Promise<IDBDatabase> }).db).name));
    again.hydrate(await again.persistence.load());
    expect(again.ready).toBe(true);
    expect(again.seq).toBe(77);
    expect([...again.topics.keys()].sort()).toEqual(["main", "root"]);
    expect(again.pins).toEqual([{ kind: "topic", id: "main" }]);
    expect(again.outbox.map((o) => o.text)).toEqual(["queued"]);
    expect(again.drafts.get("c1")).toBe("half a thought");
    expect(again.reads.get("c1")).toBe("m2");
    expect((await again.persistence.messages("c1")).map((m) => m.id)).toEqual(["m1", "m2"]);

    // a resync drops what the server owns and keeps what is Alan's
    again.bootstrap(syncResponse({ seq: 5, conversations: [] }));
    await again.persistence.idle();
    expect(await again.persistence.messages("c1")).toEqual([]);
    expect(again.outbox).toHaveLength(1);
    expect(again.drafts.get("c1")).toBe("half a thought");
  });
  it("tells only the live view, not every screen, as a reply that is shown grows", async () => {
    const s = new Store();
    s.bootstrap(syncResponse());
    let all = 0, live = 0;
    s.subscribe(() => all++);
    const stop = s.subscribeLive("c1", () => live++);
    await Promise.resolve();
    all = 0;
    const data = s.dataVersion;
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "t1", text: "Hello" });
    await Promise.resolve();
    expect(all).toBe(1); // the reply started: the pane changes
    for (let i = 0; i < 100; i++) {
      s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "t1", text: " more" });
      await Promise.resolve();
    }
    expect(all).toBe(1);
    expect(live).toBe(100);
    expect(s.liveTurn("c1")!.text).toBe("Hello" + " more".repeat(100));
    expect(s.dataVersion).toBe(data); // nothing the lists derive from
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "t2", text: "next turn" });
    await Promise.resolve();
    expect(all).toBe(2); // a new turn's reply is a change of the pane
    stop();
    s.applyReplyDelta({ type: "reply_delta", conversation_id: "c1", turn_id: "t2", text: "!" });
    await Promise.resolve();
    expect(live).toBe(100);
  });
  it("forgets which conversation a message is in once it or its conversation is deleted", () => {
    const s = new Store();
    s.bootstrap(syncResponse({ conversations: [conversation("c1", "main", { seq: 40 }), conversation("c2", "main", { seq: 41 })] }));
    s.mergeMessages("c1", [message("m1", "c1", 1), message("m2", "c1", 2)], false);
    s.applyMessage(message("m3", "c1", 3));
    s.mergeMessages("c2", [message("n1", "c2", 1)], false);
    const owners = () => (s as unknown as { messageOwner: Map<string, string> }).messageOwner;
    expect(owners().size).toBe(4);
    s.applyFeed({ type: "deleted", seq: 7000, kind: "message", id: "m2" });
    expect(owners().has("m2")).toBe(false);
    s.applyFeed({ type: "deleted", seq: 7001, kind: "conversation", id: "c1" });
    expect([...owners().keys()]).toEqual(["n1"]);
  });
});
