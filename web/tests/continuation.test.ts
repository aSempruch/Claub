import { describe, expect, it } from "vitest";
import { wakeDue } from "../src/model/continuation.ts";
import { conversation } from "./fixtures.ts";

describe("wake due", () => {
  it("is nothing without a pending continuation, or from a server before 2.29", () => {
    expect(wakeDue(conversation("c", "t"), 1000)).toBeNull();
    expect(wakeDue(conversation("c", "t", { continuation: null }), 1000)).toBeNull();
    expect(wakeDue(undefined, 1000)).toBeNull();
  });

  const now = new Date(2026, 11, 13, 16, 30).getTime() / 1000;
  const pending = { set_at: now - 600, due_at: now + 4 * 3600 - 600 };

  it("says when a timed one wakes", () => {
    expect(wakeDue(conversation("c", "t", { continuation: { ...pending, after_restart: false } }), now)).toEqual({
      label: "wakes at 20:20", title: "Set at 16:20: the agent carries on here at 20:20.", restart: false,
    });
  });

  it("says that one after a restart waits for it, not its fallback time", () => {
    expect(wakeDue(conversation("c", "t", { continuation: { ...pending, after_restart: true } }), now)).toEqual({
      label: "waiting for restart", restart: true,
      title: "Set at 16:20: the agent carries on here once Claub has restarted, or at 20:20 if it has not by then.",
    });
  });
});
