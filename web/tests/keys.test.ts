import { describe, expect, it } from "vitest";
import { KeyEngine, isTyping, parseKeys, tokenOf, type KeyState } from "../src/keys/engine.ts";
import { KEYMAP, bindings, showKeys } from "../src/keys/keymap.ts";

function rig() {
  const actions: [string, number | null][] = [];
  const states: KeyState[] = [];
  let timer: (() => void) | null = null;
  const engine = new KeyEngine(bindings(), {
    onAction: (a, c) => actions.push([a, c]),
    onState: (s) => states.push(s),
    setTimer: (fn) => (timer = fn),
    clearTimer: () => (timer = null),
  });
  const type = (...tokens: string[]) => tokens.map((t) => engine.press(t));
  return { engine, actions, states, type, pause: () => timer?.(), armed: () => timer !== null };
}
const key = (key: string, mods: Partial<{ ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean }> = {}) =>
  ({ key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...mods });

describe("key engine", () => {
  it("reads vim notation", () => {
    expect(parseKeys("<leader>ff")).toEqual(["<leader>", "f", "f"]);
    expect(parseKeys("<C-S-p>")).toEqual(["<C-S-p>"]);
    expect(parseKeys("]n")).toEqual(["]", "n"]);
    expect(parseKeys("<leader><leader>")).toEqual(["<leader>", "<leader>"]);
  });

  it("fires single keys and sequences tapped one after another", () => {
    const r = rig();
    r.type("j", "g", "g", "G", "<leader>", "f", "f", "]", "n", "<leader>", "<leader>", "<leader>", "h", "3", "z", "M");
    expect(r.actions.map((a) => a[0])).toEqual(["down", "first", "last", "find-topic", "next-needs", "toggle-read", "pin-3", "fold-all"]);
  });

  it("takes a count before a key, and a digit inside a sequence is a key", () => {
    const r = rig();
    r.type("5", "j");
    r.type("1", "2", "k");
    r.type("1", "0", "j");
    r.type("0"); // a lone 0 is not a count
    r.type("j");
    expect(r.actions).toEqual([["down", 5], ["up", 12], ["down", 10], ["down", null]]);
    r.type("<leader>", "h", "1");
    expect(r.actions[4]).toEqual(["pin-1", null]);
  });

  it("shows the menu only after the pause, and keeps it up while the sequence goes on", () => {
    const r = rig();
    r.type("<leader>");
    expect(r.engine.state).toEqual({ pending: ["<leader>"], count: null, menu: false });
    expect(r.armed()).toBe(true);
    r.pause();
    expect(r.engine.state.menu).toBe(true);
    expect(r.engine.menuEntries().find((e) => e.key === "f")).toEqual({ key: "f", action: null, prefix: ["<leader>", "f"] });
    r.type("f");
    expect(r.engine.state).toEqual({ pending: ["<leader>", "f"], count: null, menu: true });
    expect(r.engine.menuEntries().map((e) => e.key)).toEqual(["f", "b", "c", "g", "/", "r", "h"]);
    r.type("g");
    expect(r.actions).toEqual([["find-said", null]]);
    expect(r.engine.state).toEqual({ pending: [], count: null, menu: false });
  });

  it("a fast typist never sees the menu", () => {
    const r = rig();
    r.type("<leader>", "f", "f");
    expect(r.states.some((s) => s.menu)).toBe(false);
    expect(r.armed()).toBe(false);
  });

  it("Esc, Backspace and a wrong key leave a sequence without firing anything", () => {
    const r = rig();
    expect(r.type("<leader>", "<esc>")).toEqual([true, true]);
    expect(r.type("<leader>", "Q")).toEqual([true, true]); // swallowed, not passed on
    expect(r.type("7", "<esc>")).toEqual([true, true]);
    r.type("<leader>", "f");
    r.engine.back();
    expect(r.engine.state.pending).toEqual(["<leader>"]);
    r.engine.back();
    expect(r.engine.busy).toBe(false);
    expect(r.actions).toEqual([]);
    expect(r.type("Q")).toEqual([false]); // a key that means nothing is left to the browser
    expect(r.type("<esc>")).toEqual([true]);
    expect(r.actions).toEqual([["escape", null]]);
  });

  it("names the browser's key events", () => {
    expect(tokenOf(key(" "))).toBe("<leader>");
    expect(tokenOf(key("Enter"))).toBe("<cr>");
    expect(tokenOf(key("Escape"))).toBe("<esc>");
    expect(tokenOf(key("[", { ctrlKey: true }))).toBe("<esc>");
    expect(tokenOf(key("d", { ctrlKey: true }))).toBe("<C-d>");
    expect(tokenOf(key("P", { ctrlKey: true, shiftKey: true }))).toBe("<C-S-p>");
    expect(tokenOf(key("G", { shiftKey: true }))).toBe("G");
    expect(tokenOf(key("ArrowDown"))).toBe("j");
    expect(tokenOf(key("k", { metaKey: true }))).toBeNull(); // Cmd-K stays the browser's
    expect(tokenOf(key("j", { altKey: true }))).toBeNull();
    expect(tokenOf(key("Shift", { shiftKey: true }))).toBeNull();
    expect(tokenOf(key("F5"))).toBeNull();
  });

  it("does not take keys typed into a field", () => {
    expect(isTyping({ tagName: "TEXTAREA" })).toBe(true);
    expect(isTyping({ tagName: "INPUT", type: "text" })).toBe(true);
    expect(isTyping({ tagName: "INPUT", type: "search" })).toBe(true);
    expect(isTyping({ tagName: "DIV", isContentEditable: true })).toBe(true);
    expect(isTyping({ tagName: "SELECT" })).toBe(true);
    expect(isTyping({ tagName: "INPUT", type: "checkbox" })).toBe(false);
    expect(isTyping({ tagName: "BUTTON" })).toBe(false);
    expect(isTyping({ tagName: "DIV" })).toBe(false);
    expect(isTyping(null)).toBe(false);
  });

  it("has every key of section 8 of the shared design, and no key that is the start of another", () => {
    const have = new Set(KEYMAP.flatMap((d) => d.keys));
    const section8 = [
      "j", "k", "gg", "G", "<C-d>", "<C-u>", "<C-f>", "<C-b>", "M", "zz", "zt", "zb", "<C-h>", "<C-l>", "<C-j>", "<C-k>",
      "<cr>", "l", "h", "za", "zo", "zc", "zM", "zR", "-", "s", "<C-o>", "<C-i>",
      "]n", "[n", "]u", "[u", "]r", "[r", "]t", "[t", "]c", "[c", "]m", "[m", ";", ",",
      "<leader>ff", "<leader>fb", "<leader>fc", "<leader>fg", "<leader>f/", "<leader>fr", "<leader>fh", "/", "n", "N",
      "<leader>ha", "<leader>h1", "<leader>h2", "<leader>h3", "<leader>h4", "<leader>hh", "<C-S-p>", "<C-S-n>",
      "i", "a", "<esc>", "<C-c>", "<leader><leader>", "<leader>xx", "<leader>a", "<leader>cn", "<leader>cr", "<leader>cm",
      "<leader>cp", "<leader>cx", "<leader>tn", "<leader>tr", "<leader>tm", "<leader>tk", "<leader>tj", "<leader>ts", "<leader>tl",
      "<leader>tx", "<leader>tc", "g?", // not gx and yy: the conversation has no message cursor (Alan, 2026-11-28)
      // not H and L as screen rows: they switch tabs (Alan, 2026-12-02)
    ];
    expect(section8.filter((k) => !have.has(k))).toEqual([]);
    expect(() => new KeyEngine(bindings(), { onAction: () => undefined })).not.toThrow();
    expect(() => new KeyEngine([{ keys: "g", action: "a" }, { keys: "gg", action: "b" }], { onAction: () => undefined })).toThrow(/overlap/);
    expect(new Set(KEYMAP.map((d) => d.id)).size).toBe(KEYMAP.length);
    expect(showKeys("<leader>ff")).toBe("Space ff");
    expect(showKeys("<C-S-p>")).toBe("Ctrl-Shift-P");
  });
});
