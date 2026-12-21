import { describe, expect, it } from "vitest";
import { RECENT_S, RECENT_STEP, Tree, conversationMark, homeRows, isFolded, modeBadge, movedMode, orderModes, topicRows, treeConversations, type Data } from "../src/model/tree.ts";
import { ago, fuzzy } from "../src/model/fmt.ts";
import { conversation, reminder, topic } from "./fixtures.ts";

function data(): Data {
  const topics = [
    topic("root", null, { title: "" }),
    topic("main", "root", { position: 0, color: "red" }),
    topic("inv", "root", { position: 1, color: "green" }),
    topic("research", "inv", { position: 0, color: "amber" }),
    topic("funds", "research", { color: "amber", own: false }),
    topic("taxes", "inv", { position: 1, color: "green", own: false }),
    topic("old", "root", { position: 2, state: "closed", color: "teal" }),
  ];
  const conversations = [
    conversation("run", "funds", { run: "running", bucket: "running", last_activity_at: 50 }),
    conversation("unread1", "main", { attention: "unread", unread: 2 }),
    conversation("wait", "taxes", { bucket: "waiting", pending: { kind: "schedule", at: 5000 } }),
    conversation("need", "taxes", { attention: "needs_you", bucket: "needs_you", last_activity_at: 7000 }),
    conversation("gone", "main", { live: false, bucket: null }),
  ];
  return {
    topics: new Map(topics.map((t) => [t.id, t])), conversations: new Map(conversations.map((c) => [c.id, c])),
    reminders: new Map([["r1", reminder("r1", "need")]]), schedules: new Map(), pins: [{ kind: "topic", id: "inv" }, { kind: "conversation", id: "run" }],
  };
}

describe("tree", () => {
  it("places a topic dropped on a sibling before it, or after it on the lower half", () => {
    const tree = new Tree(data());
    expect(tree.dropBefore("old", "main", false)).toBe("main");
    expect(tree.dropBefore("main", "inv", true)).toBe("old");
    expect(tree.dropBefore("main", "old", true)).toBe(null);
    expect(tree.dropBefore("inv", "old", false)).toBe(undefined); // already just above it
    expect(tree.dropBefore("inv", "main", true)).toBe(undefined); // already just below it
    expect(tree.dropBefore("research", "main", false)).toBe(undefined); // not siblings
    expect(tree.dropBefore("main", "main", false)).toBe(undefined);
  });

  it("rolls the strongest mark up: needs you, then running, then unread, then waiting", () => {
    const tree = new Tree(data());
    expect(tree.mark("inv")).toEqual({ mark: "needs_you", count: 1, at: null });
    expect(tree.mark("research").mark).toBe("running");
    expect(tree.mark("main")).toEqual({ mark: "unread", count: 1, at: null });
    expect(tree.mark("root")).toEqual({ mark: "needs_you", count: 1, at: null }); // the container holds everything; it is never a row
    expect(tree.chain("funds").map((t) => t.id)).toEqual(["inv", "research", "funds"]);
    expect(tree.ordered(false).map((x) => `${x.depth}${x.topic.id}`)).toEqual(["0main", "0inv", "1research", "2funds", "1taxes"]);
    const d = data();
    d.conversations.delete("need");
    expect(new Tree(d).mark("taxes")).toEqual({ mark: "waiting", count: 0, at: 5000 });
    expect(conversationMark(d.conversations.get("run")!).mark).toBe("running");
  });

  it("starts folded except where something needs him or runs; what he set on this device wins", () => {
    const tree = new Tree(data());
    expect(isFolded(tree, "main", {})).toBe(true);
    expect(isFolded(tree, "inv", {})).toBe(false);
    expect(isFolded(tree, "research", {})).toBe(false);
    expect(isFolded(tree, "inv", { inv: true })).toBe(true);
    expect(isFolded(tree, "main", { main: false })).toBe(false);
  });

  it("lays Home out as Pinned, Recent, Topics; the root is no row, New topic only with top_level", () => {
    const rows = homeRows(new Tree(data()), { folds: {}, showClosed: false, topLevel: true });
    expect(rows.map((r) => r.key)).toEqual([
      "h:pinned", "pin:inv", "pin:run",
      "h:recent", "rec:need", "rec:unread1", "rec:wait", "rec:run",
      "h:topics", "t:main", "t:inv", "t:research", "t:funds", "tc:run", "t:taxes", "tc:need", "tc:wait",
      "a:new-topic", "a:show-closed",
    ]);
    expect(homeRows(new Tree(data()), { folds: {}, showClosed: false }).some((r) => r.key === "a:new-topic")).toBe(false);
    const need = rows.find((r) => r.key === "rec:need");
    expect(need?.kind === "conv" && need.reminder?.id).toBe("r1");
  });

  it("lists in Recent everything that needs him or works and the three newest others, newest first (Alan, 2026-12-05)", () => {
    const d = data();
    for (const c of [
      conversation("a", "main", { last_activity_at: 9000 }),
      conversation("b", "main", { last_activity_at: 8000 }),
      conversation("c", "main", { last_activity_at: 6000 }),
      conversation("d", "main", { last_activity_at: 5000 }),
      conversation("old-need", "main", { attention: "needs_you", bucket: "needs_you", last_activity_at: 10 }),
      conversation("busy", "main", { run: "running", bucket: "running", last_activity_at: 9999 }),
      conversation("tests", "main", { run: "idle", bucket: "idle", background_tasks: [{ id: "t", description: "pytest", kind: "local_bash", started_at: 1 }], last_activity_at: 20 }),
    ]) d.conversations.set(c.id, c);
    const rows = homeRows(new Tree(d), { folds: {}, showClosed: false });
    const start = rows.findIndex((r) => r.key === "h:recent");
    const end = rows.findIndex((r) => r.key === "h:topics");
    expect(rows.slice(start + 1, end).map((r) => r.key)).toEqual(["rec:busy", "rec:a", "rec:b", "rec:need", "rec:c", "rec:run", "rec:tests", "rec:old-need", "a:more-recent"]);
    const a = rows.find((r) => r.key === "rec:a");
    expect(a?.kind === "conv" && a.reminder).toBe(null);
  });

  it("leaves ephemeral conversations out of Recent, even one that works or needs him (2.32); the tree still lists them", () => {
    const d = data();
    for (const c of [
      conversation("a", "main", { last_activity_at: 9000 }),
      conversation("lights", "main", { last_activity_at: 9500, ephemeral: true }),
      conversation("lights-run", "main", { run: "running", bucket: "running", last_activity_at: 9999, ephemeral: true }),
      conversation("lights-need", "main", { attention: "needs_you", bucket: "needs_you", last_activity_at: 9998, ephemeral: true }),
    ]) d.conversations.set(c.id, c);
    const rows = homeRows(new Tree(d), { folds: {}, showClosed: false });
    const start = rows.findIndex((r) => r.key === "h:recent");
    const end = rows.findIndex((r) => r.key === "h:topics");
    const recentKeys = rows.slice(start + 1, end).map((r) => r.key);
    expect(recentKeys).toContain("rec:a");
    expect(recentKeys.filter((k) => k.startsWith("rec:lights"))).toEqual([]);
    expect(treeConversations(new Tree(d), "main", {}).shown.map((c) => c.id)).toContain("lights");
  });

  it("leaves quiet conversations out of Recent too (2.43), and the tree still lists them", () => {
    const d = data();
    for (const c of [
      conversation("a", "main", { last_activity_at: 9000 }),
      conversation("chat", "main", { last_activity_at: 9500, quiet: true }),
      conversation("chat-run", "main", { run: "running", bucket: "running", last_activity_at: 9999, quiet: true }),
    ]) d.conversations.set(c.id, c);
    const rows = homeRows(new Tree(d), { folds: {}, showClosed: false });
    const start = rows.findIndex((r) => r.key === "h:recent");
    const end = rows.findIndex((r) => r.key === "h:topics");
    const recentKeys = rows.slice(start + 1, end).map((r) => r.key);
    expect(recentKeys).toContain("rec:a");
    expect(recentKeys.filter((k) => k.startsWith("rec:chat"))).toEqual([]);
    expect(treeConversations(new Tree(d), "main", {}).shown.map((c) => c.id)).toContain("chat");
  });

  it("lets Show more under Recent add older live ones three at a time, and Show fewer go back (Alan, 2026-12-11)", () => {
    const d = data();
    for (let i = 0; i < 15; i++) d.conversations.set(`o${i}`, conversation(`o${i}`, "main", { last_activity_at: 9000 - i }));
    const section = (moreRecent: number) => {
      const rows = homeRows(new Tree(d), { folds: {}, showClosed: false, moreRecent });
      return rows.slice(rows.findIndex((r) => r.key === "h:recent") + 1, rows.findIndex((r) => r.key === "h:topics"));
    };
    expect(RECENT_STEP).toBe(3);
    // 17 others (o0-o14, unread1, wait): three shown, fourteen left.
    const first = section(0);
    expect(first.filter((r) => r.kind === "conv").length).toBe(5); // need, run + three
    expect(first.at(-1)).toMatchObject({ key: "a:more-recent", label: "Show more (14)" });
    const second = section(RECENT_STEP);
    expect(second.filter((r) => r.kind === "conv").length).toBe(8);
    expect(second.slice(-2).map((r) => r.kind === "action" && r.label)).toEqual(["Show more (11)", "Show fewer"]);
    const all = section(6 * RECENT_STEP);
    expect(all.filter((r) => r.kind === "conv").length).toBe(19);
    expect(all.slice(-1).map((r) => r.key)).toEqual(["a:fewer-recent"]);
  });

  it("gives each row one guide line per unfolded ancestor, in that ancestor's colour", () => {
    const rows = homeRows(new Tree(data()), { folds: {}, showClosed: false });
    const row = (key: string) => rows.find((r) => r.key === key) as Extract<(typeof rows)[number], { kind: "topic" | "conv" }>;
    expect(row("t:inv").guides).toEqual([]);
    expect(row("t:research").guides).toEqual(["green"]);
    expect(row("t:funds").guides).toEqual(["green", "amber"]);
    expect(row("tc:run").guides).toEqual(["green", "amber", "amber"]);
    expect(row("tc:run").depth).toBe(3);
    const funds = row("t:funds");
    expect(funds.kind === "topic" && funds.color).toBe("amber"); // inherited
  });

  it("hides closed topics until asked, and draws an unknown colour as the neutral one", () => {
    const d = data();
    d.topics.get("main")!.resolved.color = { value: "ultraviolet", from: "main" };
    const tree = new Tree(d);
    expect(tree.color(d.topics.get("main"))).toBe("unknown");
    expect(homeRows(tree, { folds: {}, showClosed: true }).some((r) => r.key === "t:old")).toBe(true);
  });

  it("lists a topic: child topics, live conversations, then older ones when asked", () => {
    const tree = new Tree(data());
    expect(topicRows(tree, "inv", { showClosed: false, folds: {}, older: false, moreOlder: false }).map((r) => r.key)).toEqual([
      "h:topics", "t:research", "t:taxes", "h:conversations", "a:older", "a:new-conversation",
    ]);
    expect(topicRows(tree, "main", { showClosed: false, folds: {}, older: true, moreOlder: false }).map((r) => r.key)).toEqual([
      "h:conversations", "c:unread1", "c:gone", "a:new-conversation",
    ]);
  });

  it("counts Older (N) from the topic, leaves it out when there are none, and counts down as pages come in", () => {
    const d = data();
    const opts = { showClosed: false, folds: {}, older: false, moreOlder: false };
    const older = (rows: ReturnType<typeof topicRows>) => rows.find((r) => r.key === "a:older");
    d.topics.get("inv")!.older = 0;
    expect(older(topicRows(new Tree(d), "inv", opts))).toBeUndefined();
    d.topics.get("main")!.older = 3;
    const tree = new Tree(d);
    expect(older(topicRows(tree, "main", opts))).toMatchObject({ label: "Older (3)" });
    expect(older(topicRows(tree, "main", { ...opts, older: true, moreOlder: true }))).toMatchObject({ label: "Older (2)" });
    expect(older(topicRows(tree, "main", { ...opts, older: true, moreOlder: false }))).toBeUndefined();
  });

  it("lists the trash apart, at the end, as Trash (N); older leaves the trash out", () => {
    const d = data();
    d.conversations.set("binned", conversation("binned", "main", { live: false, bucket: null, trashed_at: 1500 }));
    d.topics.get("main")!.older = 1;
    d.topics.get("main")!.trashed = 1;
    const tree = new Tree(d);
    const opts = { showClosed: false, folds: {}, older: false, moreOlder: false };
    expect(topicRows(tree, "main", opts).map((r) => r.key).slice(-2)).toEqual(["a:new-conversation", "a:trash"]);
    expect(topicRows(tree, "main", opts).find((r) => r.key === "a:trash")).toMatchObject({ label: "Trash (1)" });
    expect(topicRows(tree, "main", { ...opts, older: true }).map((r) => r.key)).not.toContain("c:binned");
    expect(topicRows(tree, "main", { ...opts, trash: true, moreTrash: false }).map((r) => r.key).slice(-3)).toEqual([
      "a:new-conversation", "h:trash", "c:binned",
    ]);
    d.topics.get("main")!.trashed = 0;
    d.conversations.delete("binned");
    expect(topicRows(new Tree(d), "main", opts).map((r) => r.key)).not.toContain("a:trash");
  });

  it("unfolds a child topic in place on the Topic screen, with the tree's rows and guide lines; a leaf has no arrow", () => {
    const tree = new Tree(data());
    const opts = { showClosed: false, older: false, moreOlder: false };
    const folded = topicRows(tree, "inv", { ...opts, folds: {} });
    const row = (rows: typeof folded, key: string) => rows.find((r) => r.key === key) as Extract<(typeof folded)[number], { kind: "topic" | "conv" }>;
    const research = row(folded, "t:research"), taxes = row(folded, "t:taxes");
    expect(research.kind === "topic" && [research.foldable, research.folded]).toEqual([true, true]); // everything starts folded here
    expect(taxes.kind === "topic" && taxes.foldable).toBe(true);
    const open = topicRows(tree, "inv", { ...opts, folds: { research: false, funds: false } });
    expect(open.map((r) => r.key)).toEqual([
      "h:topics", "t:research", "t:funds", "tc:run", "t:taxes", "h:conversations", "a:older", "a:new-conversation",
    ]);
    expect(row(open, "t:funds").guides).toEqual(["amber"]);
    expect(row(open, "tc:run").guides).toEqual(["amber", "amber"]);
    expect(row(open, "tc:run").depth).toBe(2);
    // a topic with nothing below it cannot be unfolded, whatever the fold state says
    const d = data();
    d.conversations.delete("run");
    const leaf = row(topicRows(new Tree(d), "research", { ...opts, folds: { funds: false } }), "t:funds");
    expect(leaf.kind === "topic" && [leaf.foldable, leaf.folded]).toEqual([false, true]);
    const home = row(homeRows(new Tree(d), { folds: { inv: false, research: false }, showClosed: false }), "t:funds");
    expect(home.kind === "topic" && home.foldable).toBe(false);
  });

  it("writes times as the phone does, and matches fuzzily", () => {
    expect([ago(1000, 1010), ago(1000, 1000 + 14 * 60), ago(1000, 1000 + 2 * 3600)]).toEqual(["now", "14m", "2h"]);
    expect(fuzzy("rsch", "Research")).not.toBeNull();
    expect(fuzzy("xyz", "Research")).toBeNull();
    expect(fuzzy("re", "Research")!.score).toBeGreaterThan(fuzzy("re", "Shared")!.score);
  });
});

describe("the machine's tab (2.15; system mode since 2.8)", () => {
  function systemData(): Data {
    const d = data();
    const sys = (t: ReturnType<typeof topic>) => ({ ...t, machine: "playground" });
    for (const t of [topic("play", "root", { position: 3, color: "blue" }), topic("claub", "play", { color: "blue", own: false })]) d.topics.set(t.id, sys(t));
    for (const c of [
      conversation("vm", "play", { last_activity_at: 9 }),
      conversation("build", "claub", { attention: "needs_you", bucket: "needs_you", last_activity_at: 8000 }),
      conversation("deploy", "claub", { run: "running", bucket: "running", last_activity_at: 60 }),
    ]) d.conversations.set(c.id, c);
    d.pins.push({ kind: "topic", id: "claub" });
    return d;
  }
  const keys = (rows: ReturnType<typeof homeRows>) => rows.map((r) => r.key);

  it("finds the machine's top-level topic by machine and puts its subtree in its tab", () => {
    const tree = new Tree(systemData());
    expect(tree.systemTopic("playground")?.id).toBe("play");
    expect([tree.modeOf("play"), tree.modeOf("claub"), tree.modeOf("taxes")]).toEqual(["playground", "playground", "agents"]);
    expect(new Tree(data()).systemTopic("playground")).toBeUndefined();
  });

  it("leaves system mode out of the agents' Home", () => {
    const k = keys(homeRows(new Tree(systemData()), { folds: {}, showClosed: false, topLevel: true, mode: "agents" }));
    expect(k).not.toContain("t:play");
    expect(k).not.toContain("rec:build");
    expect(k).not.toContain("rec:vm");
    expect(k).not.toContain("rec:deploy");
    expect(k).not.toContain("pin:claub");
    expect(k).toContain("rec:need");
    expect(k).toContain("pin:inv");
  });

  it("shows system mode as the system topic's children and its own conversations, New topic always", () => {
    const k = keys(homeRows(new Tree(systemData()), { folds: {}, showClosed: false, mode: "playground" }));
    expect(k).toEqual(["h:pinned", "pin:claub", "h:recent", "rec:build", "rec:deploy", "rec:vm",
      "h:topics", "t:claub", "tc:build", "tc:deploy", "h:conversations", "c:vm", "a:new-topic"]);
  });

  it("starts a breadcrumb under the machine's top-level topic, which the tab already names", () => {
    const tree = new Tree(systemData());
    expect(tree.path("claub").map((s) => s.id)).toEqual(["claub"]);
    expect(tree.path("play").map((s) => s.id)).toEqual(["play"]);
    expect(tree.path("taxes").map((s) => s.id)).toEqual(tree.chain("taxes").map((t) => t.id));
  });

  it("gives each machine its own tab, named after its top-level topic, with paths starting under it", () => {
    const d = systemData();
    const smf = { ...topic("smf", "root", { position: 4, color: "green" }), machine: "smedia-faculty" };
    const app = { ...topic("app", "smf", { color: "green" }), machine: "smedia-faculty" };
    d.topics.set(smf.id, smf);
    d.topics.set(app.id, app);
    d.conversations.set("ux", conversation("ux", "app", { attention: "needs_you", bucket: "needs_you", last_activity_at: 50 }));
    const tree = new Tree(d);
    expect(tree.modes()).toEqual(["agents", "playground", "smedia-faculty"]);
    expect(tree.systemTopic("smedia-faculty")?.id).toBe("smf");
    expect([tree.modeOf("app"), tree.modeOf("claub")]).toEqual(["smedia-faculty", "playground"]);
    const k = keys(homeRows(tree, { folds: {}, showClosed: false, mode: "smedia-faculty" }));
    expect(k).toContain("t:app");
    expect(k).toContain("rec:ux");
    expect(k).toContain("a:new-topic");
    expect(k).not.toContain("t:claub");
    expect(k).not.toContain("rec:build");
    expect(keys(homeRows(tree, { folds: {}, showClosed: false, mode: "playground" }))).not.toContain("rec:ux");
    expect(tree.path("app").map((s) => s.id)).toEqual(["app"]);
    expect(modeBadge(tree, "smedia-faculty")).toEqual({ needs: 1, unread: false, running: false });
  });

  it("orders the tabs as Settings.tab_order says (2.45), a tab it leaves out after the rest, an unknown id ignored", () => {
    const d = systemData();
    const smf = { ...topic("smf", "root", { position: 4 }), machine: "smedia-faculty" };
    d.topics.set(smf.id, smf);
    expect(new Tree(d).modes()).toEqual(["agents", "playground", "smedia-faculty"]);
    const settings = { tab_order: ["smedia-faculty", "gone", "agents"] } as unknown as Data["settings"];
    expect(new Tree({ ...d, settings }).modes()).toEqual(["smedia-faculty", "agents", "playground"]);
    expect(orderModes(["a", "b", "c"], [])).toEqual(["a", "b", "c"]);
    expect(orderModes(["a", "b", "c", "d"], ["c"])).toEqual(["c", "a", "b", "d"]);
  });

  it("moves a tab one place, an end staying put", () => {
    expect(movedMode(["a", "b", "c"], "b", -1)).toEqual(["b", "a", "c"]);
    expect(movedMode(["a", "b", "c"], "b", 1)).toEqual(["a", "c", "b"]);
    expect(movedMode(["a", "b", "c"], "a", -1)).toEqual(["a", "b", "c"]);
    expect(movedMode(["a", "b", "c"], "x", 1)).toEqual(["a", "b", "c"]);
  });

  it("badges a mode with what needs Alan there, whether anything is unread and whether an agent works there", () => {
    const tree = new Tree(systemData());
    expect(modeBadge(tree, "playground")).toEqual({ needs: 1, unread: false, running: true });
    expect(modeBadge(tree, "agents")).toEqual({ needs: 1, unread: true, running: true });
    const d = systemData();
    d.conversations.set("deploy", conversation("deploy", "claub", { last_activity_at: 60 }));
    expect(modeBadge(new Tree(d), "playground").running).toBe(false);
    d.conversations.set("deploy", conversation("deploy", "claub", { background_tasks: [{ id: "t" }] } as never));
    expect(modeBadge(new Tree(d), "playground").running).toBe(true);
  });
});

describe("the tree's conversations: a busy topic lists the recent ones, Show older adds five at a time", () => {
  const NOW = 1_000_000;
  const H = 3600;
  /** A topic with [n] idle live conversations an hour apart (c0 newest), and [older] that are no longer live. */
  function busy(n: number, extra: Partial<{ older: number; held: number }> = {}): Data {
    const topics = [topic("root", null, { title: "" }), topic("main", "root", { older: extra.older ?? 0 })];
    const conversations = Array.from({ length: n }, (_, i) => conversation(`c${i}`, "main", { last_activity_at: NOW - (i + 0.5) * H }));
    for (let i = 0; i < (extra.held ?? 0); i++) conversations.push(conversation(`o${i}`, "main", { live: false, bucket: null, last_activity_at: NOW - (30 + i) * H }));
    return { topics: new Map(topics.map((t) => [t.id, t])), conversations: new Map(conversations.map((c) => [c.id, c])), reminders: new Map(), schedules: new Map(), pins: [] };
  }
  const ids = (d: Data, opts: Parameters<typeof treeConversations>[2]) => treeConversations(new Tree(d), "main", { now: NOW, ...opts }).shown.map((c) => c.id);

  it("lists every live conversation of a topic with five or fewer", () => {
    expect(ids(busy(5), {})).toEqual(["c0", "c1", "c2", "c3", "c4"]);
    expect(treeConversations(new Tree(busy(5)), "main", { now: NOW }).older).toBeNull();
  });

  it("with more, lists what needs Alan, runs, is pinned or open, and fills up to five with the recent and unread", () => {
    const d = busy(12);
    expect(RECENT_S).toBe(4 * H);
    expect(ids(d, {})).toEqual(["c0", "c1", "c2", "c3"]);
    d.conversations.set("c9", { ...d.conversations.get("c9")!, attention: "unread", unread: 1 });
    d.conversations.set("c10", { ...d.conversations.get("c10")!, pinned: true });
    // c10 pinned and c11 open always; the rest fills three rows, newest first: c9 (unread) waits under Show older
    expect(ids(d, { open: "c11" })).toEqual(["c0", "c1", "c2", "c10", "c11"]);
    expect(treeConversations(new Tree(d), "main", { now: NOW, open: "c11" }).older?.label).toBe("Show older (7)");
  });

  it("caps a topic where everything is recent at five rows, but never hides what needs Alan or runs", () => {
    const d = busy(12);
    for (let i = 0; i < 12; i++) d.conversations.set(`c${i}`, { ...d.conversations.get(`c${i}`)!, last_activity_at: NOW - 60 * (i + 1) });
    expect(ids(d, {})).toEqual(["c0", "c1", "c2", "c3", "c4"]);
    for (const id of ["c6", "c7", "c8"]) d.conversations.set(id, { ...d.conversations.get(id)!, run: "running" });
    d.conversations.set("c9", { ...d.conversations.get("c9")!, bucket: "needs_you" });
    expect(ids(d, {})).toEqual(["c0", "c6", "c7", "c8", "c9"]);
    for (const id of ["c10", "c11"]) d.conversations.set(id, { ...d.conversations.get(id)!, run: "running" });
    expect(ids(d, {})).toEqual(["c6", "c7", "c8", "c9", "c10", "c11"]);
  });

  it("Show older adds the left-out live ones first, then the older ones paged in, counting what is left", () => {
    const d = busy(12, { older: 7, held: 3 });
    const at = (reveal: number, more?: boolean) => treeConversations(new Tree(d), "main", { now: NOW, reveal: { main: reveal }, moreOlder: more === undefined ? {} : { main: more } });
    expect(at(0).older?.label).toBe("Show older (15)"); // 8 live left out, 7 not live
    expect(at(5).shown.map((c) => c.id)).toEqual(["c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"]);
    expect(at(10).shown.map((c) => c.id).slice(-3)).toEqual(["c11", "o0", "o1"]);
    expect(at(10).older).toMatchObject({ label: "Show older (5)", held: 1, server: true });
    expect(at(15, false).older).toBeNull(); // everything held is shown and the server has no more pages
  });

  it("puts Show older under the topic's conversations in Home's tree", () => {
    const rows = homeRows(new Tree(busy(8)), { folds: { main: false }, showClosed: false, now: NOW });
    expect(rows.map((r) => r.key).slice(-5)).toEqual(["tc:c0", "tc:c1", "tc:c2", "tc:c3", "a:older:main"]);
    expect(rows.find((r) => r.key === "a:older:main")).toMatchObject({ kind: "action", action: "older", topicId: "main", depth: 1 });
  });
});
