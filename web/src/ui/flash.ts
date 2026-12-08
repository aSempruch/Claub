// The `s` jump's eyes: the text on screen, the matches as ranges, and their paint.
// The rules (labels, smartcase, keys) are in src/keys/flash.ts.
import { findAll, type Hit, type Labelled, type Point } from "../keys/flash.ts";
import type { Pane } from "./app.ts";

/** What a jump lands on: a row (the cursor goes there) or a button or link (it is pressed). */
export type FlashTarget = { kind: "row"; pane: Pane; key: string } | { kind: "press"; el: HTMLElement };

/** A line of text on screen inside one clickable thing, with the text nodes it is made of. */
interface Line {
  text: string;
  parts: { node: Text; at: number }[];
  block: Element;
  target: Element;
}

export interface FlashScreen {
  search(pattern: string): Hit[];
  /** The range a hit covers and what it jumps to. */
  hit(id: string): { range: Range; target: FlashTarget } | undefined;
}

const CLICKABLE = "button:not([disabled]), a[href], [data-pane] [data-key]";
const PANES: Pane[] = ["home", "topic", "conv"];

/** The text of the shell, read once per key: every visible line that belongs to something clickable. */
export function readScreen(root: Element, focused: Pane): FlashScreen {
  const styles = new Map<Element, boolean>();
  const isBlock = (el: Element) => {
    let b = styles.get(el);
    if (b === undefined) {
      const d = getComputedStyle(el).display;
      b = d !== "inline" && d !== "contents";
      styles.set(el, b);
    }
    return b;
  };
  const lines: Line[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => {
      const p = n.parentElement;
      if (!p || !n.nodeValue || p.closest(".num, .flash-layer, textarea, [aria-hidden='true']")) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
  });
  let last: Line | null = null;
  for (let n = walker.nextNode() as Text | null; n; n = walker.nextNode() as Text | null) {
    const target = n.parentElement!.closest(CLICKABLE);
    if (!target) {
      last = null;
      continue;
    }
    let block: Element = n.parentElement!;
    while (block !== target && !isBlock(block) && block.parentElement) block = block.parentElement;
    if (last && last.block === block && last.target === target) {
      last.parts.push({ node: n, at: last.text.length });
      last.text += n.nodeValue!;
    } else {
      last = { text: n.nodeValue!, parts: [{ node: n, at: 0 }], block, target };
      lines.push(last);
    }
  }

  const ranges = new Map<string, { range: Range; target: FlashTarget }>();
  const viewport = { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight };
  const clips = new Map<Element, DOMRect | typeof viewport>();
  const clipOf = (el: Element) => {
    const s = el.closest("[data-scroller]");
    if (!s) return viewport;
    let c = clips.get(s);
    if (!c) clips.set(s, (c = s.getBoundingClientRect()));
    return c;
  };
  const point = (line: Line, offset: number, end: boolean): [Text, number] => {
    let i = line.parts.length - 1;
    while (i > 0 && (end ? line.parts[i].at >= offset : line.parts[i].at > offset)) i--;
    return [line.parts[i].node, offset - line.parts[i].at];
  };
  const targetOf = (el: Element): FlashTarget => {
    const pane = el.matches("[data-key]") ? (el.closest("[data-pane]")?.getAttribute("data-pane") as Pane | undefined) : undefined;
    return pane ? { kind: "row", pane, key: el.getAttribute("data-key")! } : { kind: "press", el: el as HTMLElement };
  };
  const groupOf = (el: Element) => {
    const pane = el.closest("[data-pane]")?.getAttribute("data-pane") as Pane | undefined;
    if (!pane) return PANES.length + 1;
    return pane === focused ? 0 : 1 + PANES.indexOf(pane);
  };
  const inside = (r: DOMRect, box: { left: number; top: number; right: number; bottom: number }) =>
    r.width > 0 && r.left >= box.left - 1 && r.right <= box.right + 1 && r.top >= box.top - 1 && r.bottom <= box.bottom + 1;

  return {
    search(pattern) {
      ranges.clear();
      const hits: Hit[] = [];
      lines.forEach((line, li) => {
        const starts = findAll(line.text, pattern);
        if (!starts.length) return;
        const clip = clipOf(line.block);
        const outer = line.block.getBoundingClientRect();
        // a line cut short with an ellipsis: what sits under the "…" is not on screen
        const cut = line.block.scrollWidth > line.block.clientWidth + 1 ? 14 : 0;
        const box = { left: outer.left, top: outer.top, right: outer.right - cut, bottom: outer.bottom };
        for (const start of starts) {
          const end = start + pattern.length;
          const range = document.createRange();
          range.setStart(...point(line, start, false));
          range.setEnd(...point(line, end, true));
          const rect = range.getClientRects()[0];
          if (!rect || !inside(rect, clip) || !inside(rect, viewport) || !inside(rect, box)) continue;
          const id = `${li}:${start}`;
          ranges.set(id, { range, target: targetOf(line.target) });
          hits.push({ id, next: line.text.slice(end, end + 1), group: groupOf(line.target), x: rect.left, y: rect.top });
        }
      });
      return hits;
    },
    hit: (id) => ranges.get(id),
  };
}

/** Where distances are measured from: the cursor row of the focused pane, else the pane's top. */
export function cursorPoint(root: Element, pane: Pane, key: string | null): Point | null {
  const paneEl = root.querySelector(`[data-pane="${pane}"]`);
  const el = (key && paneEl?.querySelector(`[data-key="${CSS.escape(key)}"]`)) || paneEl?.querySelector("[data-scroller]") || paneEl;
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return { x: r.left, y: r.top };
}

/** The labels' places: just after the end of each match, over the character that follows it. */
export function labelBoxes(hits: Labelled[], screen: FlashScreen): { label: string; left: number; top: number; height: number }[] {
  const out = [];
  for (const h of hits) {
    if (!h.label) continue;
    const range = screen.hit(h.id)?.range;
    const rects = range ? range.getClientRects() : null;
    const r = rects?.[rects.length - 1];
    if (r) out.push({ label: h.label, left: r.right, top: r.top, height: r.height });
  }
  return out;
}

const hl = () => (typeof CSS !== "undefined" && "highlights" in CSS ? CSS.highlights : null);

/** The backdrop and the matches, drawn with the CSS Custom Highlight API (no change to the rows' DOM). */
export function paintFlash(root: Element | null, hits: Labelled[] | null, screen: FlashScreen | null): void {
  const reg = hl();
  if (!reg) return;
  if (!root || !hits || !screen) {
    for (const name of ["flash-backdrop", "flash-match", "flash-current"]) reg.delete(name);
    return;
  }
  const backdrop = new Highlight();
  for (const part of root.querySelectorAll(".panes, .callbar")) {
    const r = document.createRange();
    r.selectNodeContents(part);
    backdrop.add(r);
  }
  const match = new Highlight();
  const current = new Highlight();
  hits.forEach((h, i) => {
    const range = screen.hit(h.id)?.range;
    if (range) (i === 0 ? current : match).add(range);
  });
  backdrop.priority = 0;
  match.priority = 1;
  current.priority = 2;
  reg.set("flash-backdrop", backdrop);
  reg.set("flash-match", match);
  reg.set("flash-current", current);
}
