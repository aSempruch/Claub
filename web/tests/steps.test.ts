import { describe, expect, it } from "vitest";
import type { ActivityItem } from "@protocol";
import { inlineSteers, stepsSpanSeconds, toolCategory, withSteers } from "../src/model/steps.ts";
import { conversation, message } from "./fixtures.ts";

function item(id: string, at: number): ActivityItem {
  return { id, kind: "tool", tool: "Read", server: null, label: "Read", detail: id, changing: false, subagent: false, text: null, at };
}

describe("steered messages among a turn's steps", () => {
  it("go before the first step that came after them", () => {
    const steer = message("m2", "c1", 2, { role: "user", steered: true, turn_id: "u1", at: 15 });
    const entries = withSteers([item("a", 10), item("b", 20), item("c", 30)], [steer]);
    expect(entries.map((e) => e.kind === "steer" ? e.message.id : e.item.id)).toEqual(["a", "m2", "b", "c"]);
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
    const live = { turn_id: "u1", items: [], text: "", seen_at: 0 };
    expect(inlineSteers(list, running, live).map((m) => m.id)).toEqual(["m2"]);
    expect(inlineSteers(list, running, undefined)).toEqual([]);
    expect(inlineSteers(list, conversation("c1", "main", { run: "idle" }), live)).toEqual([]);
    expect(inlineSteers(list, conversation("c1", "main", { run: "idle" }), { ...live, text: "Half" }).map((m) => m.id)).toEqual(["m2"]);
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
  });

  it("computes turn span in whole seconds when at least 1s", () => {
    expect(stepsSpanSeconds([])).toBeNull();
    expect(stepsSpanSeconds([item("a", 10)])).toBeNull();
    expect(stepsSpanSeconds([item("a", 10), item("b", 10.3)])).toBeNull();
    expect(stepsSpanSeconds([item("a", 10), item("b", 24.4)])).toBe(14);
  });
});
