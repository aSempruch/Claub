// The `s` jump, as flash.nvim does it: type the text you want, then the label next to it.
// No DOM here: src/ui/flash.ts finds the text on screen and turns matches into hits.
//
// Alan's Neovim gives flash.nvim no options (`opts = {}`) and sets `ignorecase` and `smartcase`,
// so these are flash's defaults read through those two options:
//   labels "asdfghjklqwertyuiopzxcvbnm", then the same in upper case (label.uppercase);
//   search.mode "exact" (the text literally), case-insensitive unless the pattern has a capital;
//   a label is never the character after any match, in either case (ignorecase), so typing on
//   always extends the search; label.current: the first match is labelled too, Enter jumps to it;
//   label.distance: labels go to the matches nearest the cursor first, in the focused pane first;
//   label.reuse "lowercase": a match keeps its lower-case label while the pattern grows;
//   no labels until a character is typed; a character that matches nothing ends the jump;
//   jump.autojump false: one match left is still a label to type (or Enter).

export const LABELS = "asdfghjklqwertyuiopzxcvbnm";
export const AUTOJUMP = false;

/** Every label in the order flash hands them out: lower case, then upper case. */
export const ALL_LABELS: string[] = [...new Set([...LABELS, ...LABELS.toUpperCase()])];

/** smartcase: a capital letter in the pattern makes the search case-sensitive. */
export function caseSensitive(pattern: string): boolean {
  return pattern !== pattern.toLowerCase();
}

/** Lower case one character at a time, so offsets in the result are offsets in the text. */
function fold(text: string): string {
  let out = "";
  for (const ch of text) {
    const low = ch.toLowerCase();
    out += low.length === ch.length ? low : ch;
  }
  return out;
}

/** Where the pattern starts in the text, matched literally (overlapping matches included). */
export function findAll(text: string, pattern: string): number[] {
  if (!pattern) return [];
  const hay = caseSensitive(pattern) ? text : fold(text);
  const needle = caseSensitive(pattern) ? pattern : fold(pattern);
  const out: number[] = [];
  for (let i = hay.indexOf(needle); i !== -1; i = hay.indexOf(needle, i + 1)) out.push(i);
  return out;
}

/** One match on screen. `next` is the character after it ("" at the end of its line). */
export interface Hit {
  id: string;
  next: string;
  /** 0 for the focused pane; other panes and the rest of the screen after it, in order. */
  group: number;
  x: number;
  y: number;
}

export interface Labelled extends Hit {
  label: string | null;
}

export interface Point { x: number; y: number }

/** Matches in the order labels go to them: the focused pane by distance from the cursor, then the rest top to bottom. */
export function order<T extends Hit>(hits: T[], cursor: Point | null): T[] {
  const width = 100000; // a pixel row outweighs any column, as a line does in flash's distance
  const dist = (h: Hit) => (cursor ? Math.abs(h.y * width + h.x - (cursor.y * width + cursor.x)) : h.y * width + h.x);
  return [...hits].sort((a, b) => {
    if (a.group !== b.group) return a.group - b.group;
    if (a.group === 0) return dist(a) - dist(b);
    return a.y - b.y || a.x - b.x;
  });
}

/** The labels no match can be extended by. */
export function usableLabels(hits: Hit[], pattern: string): string[] {
  if (!pattern) return [];
  const blocked = new Set(hits.map((h) => h.next.toLowerCase()).filter(Boolean));
  return ALL_LABELS.filter((l) => !blocked.has(l.toLowerCase()));
}

/**
 * Labels for the hits, flash's labeler: the hits are ordered, those that had a lower-case label
 * keep it while it is still usable, then the rest take the free labels in order until none are left.
 * Returns the hits in label order and the remembered labels for the next keystroke.
 */
export function assignLabels(
  hits: Hit[], pattern: string, cursor: Point | null, used: Record<string, string> = {},
): { hits: Labelled[]; used: Record<string, string> } {
  const sorted: Labelled[] = order(hits, cursor).map((h) => ({ ...h, label: null }));
  const free = usableLabels(hits, pattern);
  const take = (label: string) => free.splice(free.indexOf(label), 1);
  const keep = { ...used };
  for (const h of sorted) {
    const before = used[h.id];
    if (before && free.includes(before)) {
      h.label = before;
      take(before);
    }
  }
  for (const h of sorted) {
    if (!free.length) break;
    if (h.label) continue;
    h.label = free[0];
    take(free[0]);
    if (h.label === h.label.toLowerCase()) keep[h.id] = h.label;
  }
  return { hits: sorted, used: keep };
}

export interface FlashState {
  pattern: string;
  hits: Labelled[];
  used: Record<string, string>;
}

export const EMPTY: FlashState = { pattern: "", hits: [], used: {} };

/** The state for a pattern: its hits searched afresh and labelled, keeping the labels they had. */
export function flashSearch(
  state: FlashState, pattern: string, search: (pattern: string) => Hit[], cursor: Point | null,
): FlashState {
  const found = assignLabels(pattern ? search(pattern) : [], pattern, cursor, state.used);
  return { pattern, hits: found.hits, used: found.used };
}

export type FlashResult =
  | { kind: "continue"; state: FlashState }
  | { kind: "cancel" }
  | { kind: "jump"; hit: Labelled };

/**
 * One key while the jump is open. `search` returns the hits on screen for a pattern; `cursor`
 * is where distances are measured from. Keys are the engine's tokens ("<esc>", "<cr>", "<bs>",
 * "<leader>" for the space bar, or one character).
 */
export function flashStep(
  state: FlashState, token: string, search: (pattern: string) => Hit[], cursor: Point | null,
): FlashResult {
  const relabel = (pattern: string) => flashSearch(state, pattern, search, cursor);
  if (token === "<esc>") return { kind: "cancel" };
  if (token === "<cr>") return state.hits.length ? { kind: "jump", hit: state.hits[0] } : { kind: "cancel" };
  if (token === "<bs>") return { kind: "continue", state: relabel(state.pattern.slice(0, -1)) };
  const ch = token === "<leader>" ? " " : token;
  if ([...ch].length !== 1) return { kind: "cancel" };
  const labelled = state.hits.find((h) => h.label === ch);
  if (labelled) return { kind: "jump", hit: labelled };
  const next = relabel(state.pattern + ch);
  if (!next.hits.length) return { kind: "cancel" };
  if (next.hits.length === 1 && AUTOJUMP) return { kind: "jump", hit: next.hits[0] };
  return { kind: "continue", state: next };
}
