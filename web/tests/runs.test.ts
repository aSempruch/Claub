import { describe, expect, it } from "vitest";
import { startsRun } from "../src/model/runs.ts";
import { message } from "./fixtures.ts";

describe("runs of the agent's messages", () => {
  const first = message("m1", "c1", 1, { role: "agent", turn_id: "u1", at: 100 });

  it("start after the agent's message from more than a minute earlier", () => {
    expect(startsRun(message("m2", "c1", 2, { role: "agent", turn_id: "u1", at: 161 }), first)).toBe(true);
  });

  it("continue within a minute of the same turn", () => {
    expect(startsRun(message("m2", "c1", 2, { role: "agent", turn_id: "u1", at: 160 }), first)).toBe(false);
  });

  it("start with another turn however soon", () => {
    expect(startsRun(message("m2", "c1", 2, { role: "agent", turn_id: "u2", at: 105 }), first)).toBe(true);
  });

  it("need no divider after Alan's message or as the first message", () => {
    const user = message("m0", "c1", 0, { role: "user", turn_id: "u1", at: 0 });
    expect(startsRun(first, user)).toBe(false);
    expect(startsRun(first, undefined)).toBe(false);
  });
});
