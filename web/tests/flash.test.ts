import { describe, expect, it } from "vitest";
import {
  ALL_LABELS, EMPTY, assignLabels, caseSensitive, findAll, flashStep, usableLabels, type FlashState, type Hit,
} from "../src/keys/flash.ts";

/** A tiny screen: lines of text, one above the other, all in the focused pane. */
function screen(lines: string[]) {
  return (pattern: string): Hit[] =>
    lines.flatMap((text, y) =>
      findAll(text, pattern).map((x) => ({ id: `${y}:${x}`, next: text.slice(x + pattern.length, x + pattern.length + 1), group: 0, x: x * 8, y: y * 30 })),
    );
}

function typeAll(lines: string[], keys: string[], cursor = { x: 0, y: 0 }) {
  const search = screen(lines);
  let state: FlashState = EMPTY;
  for (const k of keys) {
    const r = flashStep(state, k, search, cursor);
    if (r.kind !== "continue") return r;
    state = r.state;
  }
  return { kind: "continue" as const, state };
}

describe("flash matcher", () => {
  it("matches the text literally, ignoring case unless the pattern has a capital (smartcase)", () => {
    expect(findAll("Research and research", "res")).toEqual([0, 13]);
    expect(findAll("Research and research", "Res")).toEqual([0]);
    expect(findAll("a.b axb", "a.b")).toEqual([0]); // literal, not a regular expression
    expect(findAll("aaa", "aa")).toEqual([0, 1]);
    expect(findAll("anything", "")).toEqual([]);
    expect(caseSensitive("roth")).toBe(false);
    expect(caseSensitive("Roth")).toBe(true);
  });

  it("hands out flash's labels: home row first, then the upper case ones", () => {
    expect(ALL_LABELS.slice(0, 5).join("")).toBe("asdfg");
    expect(ALL_LABELS).toHaveLength(52);
    expect(ALL_LABELS[26]).toBe("A");
  });

  it("never gives a label that is the next character of any match, in either case", () => {
    const hits = screen(["Shopping", "Shelf", "sharp", "Sheet"])("sh");
    // next characters: o, e, a, e
    const free = usableLabels(hits, "sh");
    for (const c of ["o", "e", "a", "O", "E", "A"]) expect(free).not.toContain(c);
    const { hits: labelled } = assignLabels(hits, "sh", { x: 0, y: 0 });
    for (const h of labelled) expect(["o", "e", "a"]).not.toContain(h.label!.toLowerCase());
    expect(labelled.map((h) => h.label)).toEqual(["s", "d", "f", "g"]);
  });

  it("labels nothing before a character is typed", () => {
    expect(usableLabels(screen(["abc"])("a"), "")).toEqual([]);
    const r = flashStep(EMPTY, "<bs>", screen(["abc"]), null);
    expect(r).toMatchObject({ kind: "continue", state: { pattern: "", hits: [] } });
  });

  it("labels the matches nearest the cursor first, the focused pane before the others", () => {
    const hits: Hit[] = [
      { id: "far", next: "", group: 0, x: 0, y: 300 },
      { id: "other", next: "", group: 1, x: 0, y: 0 },
      { id: "near", next: "", group: 0, x: 0, y: 120 },
    ];
    const { hits: labelled } = assignLabels(hits, "x", { x: 0, y: 100 });
    expect(labelled.map((h) => [h.id, h.label])).toEqual([["near", "a"], ["far", "s"], ["other", "d"]]);
  });

  it("keeps a match's lower-case label as the pattern grows", () => {
    const lines = ["Roth IRA", "Research", "Remote"];
    const r1 = typeAll(lines, ["r"]);
    if (r1.kind !== "continue") throw new Error("ended");
    const before = Object.fromEntries(r1.state.hits.map((h) => [h.id, h.label]));
    const r2 = typeAll(lines, ["r", "e"]);
    if (r2.kind !== "continue") throw new Error("ended");
    // "Re" matches Research (next "s") and Remote (next "m"); their labels stay unless now blocked
    for (const h of r2.state.hits) if (!["s", "m"].includes(before[h.id]!)) expect(h.label).toBe(before[h.id]);
  });

  it("typing continues the search when the character is not a label, and jumps when it is", () => {
    const lines = ["Shopping", "Investing", "Main"];
    const r = typeAll(lines, ["i"]);
    if (r.kind !== "continue") throw new Error("ended");
    // i matches Shopp[i]ng (next n), [I]nvesting (next n), Invest[i]ng (next n), Ma[i]n (next n): n is never a label
    expect(r.state.hits.every((h) => h.label !== "n")).toBe(true);
    const more = typeAll(lines, ["i", "n"]);
    expect(more.kind).toBe("continue");
    if (more.kind === "continue") expect(more.state.pattern).toBe("in");
    const invest = r.state.hits.find((h) => h.id === "1:0")!;
    const jump = typeAll(lines, ["i", invest.label!]);
    expect(jump).toMatchObject({ kind: "jump", hit: { id: "1:0" } });
  });

  it("Backspace shortens the pattern and labels again", () => {
    const lines = ["Roth IRA", "Research"];
    const r = typeAll(lines, ["r", "o", "<bs>"]);
    expect(r.kind).toBe("continue");
    if (r.kind !== "continue") return;
    expect(r.state.pattern).toBe("r");
    expect(r.state.hits.map((h) => h.id).sort()).toEqual(["0:0", "0:6", "1:0", "1:5"]); // R(oth), (I)R(A), R(esearch), resea(r)ch
    expect(r.state.hits.every((h) => h.label)).toBe(true);
    const empty = typeAll(lines, ["r", "<bs>"]);
    expect(empty).toMatchObject({ kind: "continue", state: { pattern: "", hits: [] } });
  });

  it("Enter jumps to the first match, Esc cancels, a character that matches nothing ends it", () => {
    const lines = ["Main", "Maintenance"];
    expect(typeAll(lines, ["m", "a", "<cr>"])).toMatchObject({ kind: "jump", hit: { id: "0:0" } });
    expect(typeAll(lines, ["m", "<esc>"])).toEqual({ kind: "cancel" });
    expect(typeAll(lines, ["<cr>"])).toEqual({ kind: "cancel" });
    expect(typeAll(lines, ["m", "a", "q", "q"])).toEqual({ kind: "cancel" });
    expect(typeAll(lines, ["m", "<C-x>"])).toEqual({ kind: "cancel" });
  });

  it("does not jump by itself on a single match (jump.autojump is off)", () => {
    const r = typeAll(["Roth IRA", "Research"], ["r", "o"]);
    expect(r.kind).toBe("continue");
    if (r.kind === "continue") expect(r.state.hits).toHaveLength(1);
  });

  it("takes the space bar as a space", () => {
    const r = typeAll(["Roth IRA", "Rothko"], ["h", "<leader>"]);
    expect(r.kind).toBe("continue");
    if (r.kind === "continue") expect(r.state.hits.map((h) => h.id)).toEqual(["0:3"]);
  });

  it("an upper-case letter that is not a label makes the search case-sensitive", () => {
    const r = typeAll(["roth", "Roth"], ["R"]);
    expect(r.kind).toBe("continue");
    if (r.kind === "continue") expect(r.state.hits.map((h) => h.id)).toEqual(["1:0"]);
  });

  it("runs out of labels after 52 matches, leaving the rest unlabelled", () => {
    const lines = Array.from({ length: 60 }, () => "x");
    const r = typeAll(lines, ["x"]);
    if (r.kind !== "continue") throw new Error("ended");
    expect(r.state.hits.filter((h) => h.label)).toHaveLength(52);
  });
});
