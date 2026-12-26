import { describe, expect, it } from "vitest";
import { wakeDue } from "../src/model/continuation.ts";
import { conversation } from "./fixtures.ts";

describe("wake due", () => {
  it("is nothing without a pending continuation, or from a server before 2.29", () => {
    expect(wakeDue(conversation("c", "t"), 1000)).toBeNull();
    expect(wakeDue(conversation("c", "t", { continuation: null }), 1000)).toBeNull();
    expect(wakeDue(undefined, 1000)).toBeNull();
  });

  it("says when it wakes at the latest, and never that a deploy is queued", () => {
    const now = new Date(2026, 11, 13, 16, 30).getTime() / 1000;
    const c = conversation("c", "t", { continuation: { set_at: now - 600, due_at: now + 4 * 3600 - 600 } });
    expect(wakeDue(c, now)).toEqual({
      label: "wakes by 20:20",
      title: "At 16:20 the agent set itself to continue here at 20:20, or sooner if Claub restarts.",
    });
  });
});
