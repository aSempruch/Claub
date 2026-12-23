// Agent text is Markdown. It is parsed by marked and cleaned by DOMPurify before it reaches the
// page, since a reply may quote anything.
import DOMPurify from "dompurify";
import { marked } from "marked";
import { claubLink } from "../model/links.ts";

marked.setOptions({ gfm: true, breaks: true });

const here = () => (typeof location === "undefined" ? "" : location.origin);
const attr = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;");

// A link to Claub in backticks is still a link: agents often write URLs as code.
marked.use({ renderer: {
  codespan({ text }) {
    return claubLink(text, here()) ? `<a href="${attr(text)}">${attr(text)}</a>` : false;
  },
} });

let hooked = false;
function hook(): void {
  if (hooked) return;
  hooked = true;
  DOMPurify.addHook("afterSanitizeAttributes", (node) => {
    if (node.tagName === "A") {
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer");
      // A link to Claub itself: what it opens, and whether its text is only its URL (`useClaubLinks` gives it a title).
      const href = node.getAttribute("href") ?? "", link = claubLink(href, here());
      if (link) {
        node.setAttribute("data-claub", `${link.kind}:${link.id}`);
        if (node.textContent?.trim() === href) node.setAttribute("data-bare", "");
      }
    }
  });
}

/** How much text (sources and their HTML, in characters) the cache of rendered Markdown holds at most. */
export const CACHE_CHARS = 2_000_000;

/**
 * Rendered Markdown by its source, least recently used first, bounded by the size of what it holds
 * rather than by a count (a few long replies weigh more than many short ones).
 */
class Cache {
  private map = new Map<string, string>();
  private total = 0;
  get(text: string): string | undefined {
    const html = this.map.get(text);
    if (html !== undefined) {
      this.map.delete(text);
      this.map.set(text, html);
    }
    return html;
  }
  set(text: string, html: string): void {
    const weight = text.length + html.length;
    if (weight > CACHE_CHARS / 4) return;
    this.map.set(text, html);
    this.total += weight;
    for (const [k, v] of this.map) {
      if (this.total <= CACHE_CHARS) break;
      this.map.delete(k);
      this.total -= k.length + v.length;
    }
  }
  has(text: string): boolean {
    return this.map.has(text);
  }
  size(): number {
    return this.map.size;
  }
  chars(): number {
    return this.total;
  }
  clear(): void {
    this.map.clear();
    this.total = 0;
  }
}

export const markdownCache = new Cache();

/**
 * Agent Markdown as safe HTML. `live`: a reply still being written, whose every prefix would otherwise
 * fill the cache with text that is never shown again; it is rendered and not kept.
 */
export function renderMarkdown(text: string, opts: { live?: boolean } = {}): string {
  const have = markdownCache.get(text);
  if (have !== undefined) return have;
  hook();
  const html = DOMPurify.sanitize(marked.parse(text, { async: false }) as string, { USE_PROFILES: { html: true }, FORBID_TAGS: ["style", "form", "input", "img"] });
  if (!opts.live) markdownCache.set(text, html);
  return html;
}

/** A live reply is rendered again at most this often (ms): each render parses and sanitises all of it. */
export const LIVE_RENDER_MS = 80;

/**
 * When a growing reply is rendered again: at once if the last render is [LIVE_RENDER_MS] old, else the
 * text last shown stays and `wait` says when to draw again (the caller sets a timer), so the newest
 * text is always shown in the end.
 */
export class LiveThrottle {
  private shown: string | null = null;
  private at = -Infinity;
  take(text: string, now: number): { text: string; wait: number } {
    if (text === this.shown) return { text, wait: 0 };
    if (this.shown === null || now - this.at >= LIVE_RENDER_MS) {
      this.shown = text;
      this.at = now;
      return { text, wait: 0 };
    }
    return { text: this.shown, wait: LIVE_RENDER_MS - (now - this.at) };
  }
}

/** A search snippet: « and » mark the match. */
export function snippetParts(snippet: string): { text: string; hit: boolean }[] {
  const out: { text: string; hit: boolean }[] = [];
  for (const part of snippet.split(/(«[^»]*»)/)) {
    if (!part) continue;
    if (part.startsWith("«")) out.push({ text: part.slice(1, -1), hit: true });
    else out.push({ text: part, hit: false });
  }
  return out;
}
