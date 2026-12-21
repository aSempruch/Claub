import { describe, expect, it } from "vitest";
import { ModifierTap } from "../src/keys/modtap.ts";

const alt = (code = "AltLeft", repeat = false) => ({ key: "Alt", code, repeat });

describe("Option tapped on its own (dictation's toggle)", () => {
  it("is a tap when pressed and let go alone, left or right", () => {
    const t = new ModifierTap("Alt");
    t.keydown(alt(), 0);
    expect(t.keyup(alt(), 100)).toBe(true);
    t.keydown(alt("AltRight"), 200);
    expect(t.keyup(alt("AltRight"), 300)).toBe(true);
  });

  it("is no tap with another key in between (Option-j), held too long, after a click, or let go twice", () => {
    const t = new ModifierTap("Alt");
    t.keydown(alt(), 0);
    t.keydown({ key: "∆", code: "KeyJ" }, 50);
    expect(t.keyup(alt(), 100)).toBe(false);
    t.keydown(alt(), 200);
    expect(t.keyup(alt(), 900)).toBe(false);
    t.keydown(alt(), 1000);
    t.cancel();
    expect(t.keyup(alt(), 1050)).toBe(false);
    t.keydown(alt(), 2000);
    t.keydown(alt("AltLeft", true), 2100); // auto-repeat keeps the first press
    expect(t.keyup(alt(), 2200)).toBe(true);
    expect(t.keyup(alt(), 2250)).toBe(false);
  });
});
