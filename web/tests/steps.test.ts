import { describe, expect, it } from "vitest";
import type { ActivityItem } from "@protocol";
import { heldMessages, inlineSteers, stepsSpanSeconds, toolCategory, withSteers } from "../src/model/steps.ts";
import { conversation, message } from "./fixtures.ts";

function item(id: string, at: number): ActivityItem {
  return { id, kind: "tool", tool: "Read", server: null, label: "Read", detail: id, changing: false, subagent: false, text: null, at };
}

describe("steered messages among a turn's steps", () => {
  it("orders an ACP receipt by acceptance and keeps the next queued message held", () => {
    const receipt = message("m2", "c1", 2, {role: "user", steered: true, turn_id: "u1", at: 5, accepted_at: 15});
    const queued = message("m3", "c1", 3, {role: "user", turn_id: "u2"});
    expect(withSteers([item("a", 10), item("b", 20)], [receipt])[1].kind).toBe("steer");
    expect(heldMessages([receipt, queued], conversation("c1", "main", {run: "running", turn_id: "u1", waiting: 1}))).toEqual([queued]);
  });
  it("go before the first step that came after them", () => {
    const steer = message("m2", "c1", 2, { role: "user", steered: true, turn_id: "u1", at: 15 });
    const entries = withSteers([item("a", 10), item("b", 20), item("c", 30)], [steer]);
    expect(entries.map((e) => e.kind === "steer" ? e.message.id : e.item.id)).toEqual(["a", "m2", "b", "c"]);
  });

  it("go where the agent read them, not where they were sent (2.52)", () => {
    const steer = message("m2", "c1", 2, { role: "user", steered: true, turn_id: "u1", at: 15, taken_at: 25 });
    const entries = withSteers([item("a", 10), item("b", 20), item("c", 30)], [steer]);
    expect(entries.map((e) => e.kind === "steer" ? e.message.id : e.item.id)).toEqual(["a", "b", "m2", "c"]);
  });

  it("go last when no step came after them yet", () => {
    const steer = message("m2", "c1", 2, { role: "user", steered: true, turn_id: "u1", at: 40 });
    const entries = withSteers([item("a", 10)], [steer]);
    expect(entries.map((e) => e.kind === "steer" ? e.message.id : e.item.id)).toEqual(["a", "m2"]);
  });

  it("are the running turn's steered messages only", () => {
    const list = [
      message("m1", "c1", 1, { role: "user", turn_id: "u1" }),
      message("m2", "c1", 2, { role: "user", steered: true, turn_id: "u1" }),
      message("m3", "c1", 3, { role: "user", steered: true, turn_id: "u0" }),
    ];
    const running = conversation("c1", "main", { run: "running", turn_id: "u1" });
    const live = { turn_id: "u1", items: [], running: [], text: "", seen_at: 0 };
    expect(inlineSteers(list, running, live).map((m) => m.id)).toEqual(["m2"]);
    expect(inlineSteers(list, running, undefined).map((m) => m.id)).toEqual(["m2"]);
    expect(inlineSteers(list, conversation("c1", "main", { run: "idle" }), live)).toEqual([]);
    expect(inlineSteers(list, conversation("c1", "main", { run: "idle" }), { ...live, text: "Half" }).map((m) => m.id)).toEqual(["m2"]);
  });
});

describe("messages the running turn has not read", () => {
  const user = (id: string, order: number, extra = {}) => message(id, "c1", order, { role: "user", client_id: id, turn_id: "u1", ...extra });
  const running = (waiting: number) => conversation("c1", "main", { run: "running", turn_id: "u1", waiting });
  const live = { turn_id: "u1", items: [], running: [], text: "", seen_at: 0 };
  const ids = (list: { id: string }[]) => list.map((m) => m.id);

  it("are held, not drawn among the steps, until it takes them in", () => {
    const list = [user("m1", 1), user("m2", 2, { steered: true, taken_at: 1005 }), user("m3", 3, { steered: true, taken_at: null })];
    expect(ids(heldMessages(list, running(1)))).toEqual(["m3"]);
    expect(ids(inlineSteers(list, running(1), live))).toEqual(["m2"]);
    expect(heldMessages(list, conversation("c1", "main", { run: "idle", turn_id: null }))).toEqual([]);
  });

  it("are not held when the server counts none waiting (one before 2.52)", () => {
    const list = [user("m1", 1), user("m2", 2, { steered: true })];
    expect(heldMessages(list, running(0))).toEqual([]);
    expect(ids(inlineSteers(list, running(0), live))).toEqual(["m2"]);
  });

  it("include those queued behind it, and one whose send is still being answered", () => {
    const list = [user("m0", 0, { turn_id: "u0" }), user("m1", 1), user("m2", 2, { turn_id: "u2" }), user("m3", 3, { turn_id: null })];
    expect(ids(heldMessages(list, running(1)))).toEqual(["m2", "m3"]);
  });
});

describe("timeline rail helpers", () => {
  it("maps tool items to icon categories", () => {
    expect(toolCategory({ ...item("a", 1), tool: "Read" })).toBe("file");
    expect(toolCategory({ ...item("a", 1), tool: "Grep" })).toBe("search");
    expect(toolCategory({ ...item("a", 1), tool: "Edit" })).toBe("edit");
    expect(toolCategory({ ...item("a", 1), tool: "WebFetch" })).toBe("web");
    expect(toolCategory({ ...item("a", 1), tool: "Bash" })).toBe("terminal");
    expect(toolCategory({ ...item("a", 1), tool: "exec", server: "remote-workspace" })).toBe("mcp");
    // 2.28: a remote-workspace call comes as the built-in it mirrors, so it takes that one's icon.
    expect(toolCategory({ ...item("a", 1), tool: "Bash", remote: "homelab" })).toBe("terminal");
    expect(toolCategory({ ...item("a", 1), tool: "List", remote: "homelab" })).toBe("search");
  });

  it("computes turn span in whole seconds when at least 1s", () => {
    expect(stepsSpanSeconds([])).toBeNull();
    expect(stepsSpanSeconds([item("a", 10)])).toBeNull();
    expect(stepsSpanSeconds([item("a", 10), item("b", 10.3)])).toBeNull();
    expect(stepsSpanSeconds([item("a", 10), item("b", 24.4)])).toBe(14);
  });
});
