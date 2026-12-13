import { describe, expect, it } from "vitest";
import { deployQueued } from "../src/model/continuation.ts";
import { conversation } from "./fixtures.ts";

describe("deploy queued", () => {
  it("is nothing without a pending continuation, or from a server before 2.29", () => {
    expect(deployQueued(conversation("c", "t"), 1000)).toBeNull();
    expect(deployQueued(conversation("c", "t", { continuation: null }), 1000)).toBeNull();
    expect(deployQueued(undefined, 1000)).toBeNull();
  });

  it("says when it was set and when it wakes anyway", () => {
    const now = new Date(2026, 11, 13, 16, 30).getTime() / 1000;
    const c = conversation("c", "t", { continuation: { set_at: now - 600, due_at: now + 4 * 3600 - 600 } });
    expect(deployQueued(c, now)).toBe("Deploy queued: the agent set a continuation at 16:20 and waits for Claub to "
      + "restart. It wakes when Claub is back, or at 20:20 if no restart came by then.");
  });
});
