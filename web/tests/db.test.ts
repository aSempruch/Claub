import "fake-indexeddb/auto";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Db } from "../src/data/db.ts";
import { Store } from "../src/data/store.ts";
import { conversation, syncResponse, topic } from "./fixtures.ts";

let n = 0;
const fresh = () => new Db(`claub-db-test-${++n}`);

describe("the local copy's writes", () => {
  afterEach(() => vi.restoreAllMocks());

  it("a catch-up page of many items is one transaction, not one per item", async () => {
    const db = fresh();
    const store = new Store(db);
    store.bootstrap(syncResponse());
    await db.idle();
    const tx = vi.spyOn(IDBDatabase.prototype, "transaction");
    for (let i = 0; i < 1000; i++) {
      const c = conversation(`k${i}`, "main", { seq: 1000 + i });
      store.applyFeed({ type: "conversation", seq: c.seq, conversation: c });
    }
    store.applyFeed({ type: "topic", seq: 5000, topic: topic("t2", "root", { seq: 5000 }) });
    store.setSeq(5000);
    await db.idle();
    expect(tx.mock.calls.filter((c) => c[1] === "readwrite")).toHaveLength(1);
    const back = await db.load();
    expect(back.conversations).toHaveLength(1001);
    expect(back.topics.map((t) => t.id)).toContain("t2");
    expect(back.seq).toBe(5000);
  });

  it("keeps the order of writes within a burst", async () => {
    const db = fresh();
    db.put("drafts", [{ id: "a", text: "one" }]);
    db.remove("drafts", ["a"]);
    db.put("drafts", [{ id: "b", text: "two" }]);
    db.put("topics", [topic("x", "root")]);
    db.clearServerData();
    db.put("topics", [topic("y", "root")]);
    await db.idle();
    const back = await db.load();
    expect(back.drafts).toEqual([{ id: "b", text: "two" }]);
    expect(back.topics.map((t) => t.id)).toEqual(["y"]);
  });

  it("one write that cannot be stored does not lose the others", async () => {
    const db = fresh();
    db.put("drafts", [{ id: "a", text: "kept" }]);
    db.put("drafts", [{ id: "bad", text: () => 1 }]); // not cloneable
    db.put("drafts", [{ id: "c", text: "kept too" }]);
    await db.idle();
    expect((await db.load()).drafts.map((d) => d.id).sort()).toEqual(["a", "c"]);
  });
});
