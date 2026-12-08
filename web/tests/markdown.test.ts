import { describe, expect, it, vi } from "vitest";

// DOMPurify needs a DOM, which these Node tests do not have; the cache and the throttle are what is tested here.
vi.mock("dompurify", () => ({ default: { addHook: () => undefined, sanitize: (html: string) => html } }));
import { CACHE_CHARS, LIVE_RENDER_MS, LiveThrottle, markdownCache, renderMarkdown } from "../src/ui/markdown.ts";

describe("markdown cache", () => {
  it("caches finished text but never a live reply's", () => {
    markdownCache.clear();
    renderMarkdown("**done**");
    expect(markdownCache.size()).toBe(1);
    let text = "";
    for (let i = 0; i < 50; i++) {
      text += "word ";
      renderMarkdown(text, { live: true });
    }
    expect(markdownCache.size()).toBe(1);
  });

  it("keeps the cache under its size by dropping the least recently used", () => {
    markdownCache.clear();
    const big = (n: number) => `${n} ` + "x".repeat(50_000);
    renderMarkdown(big(0));
    for (let i = 1; i < 200; i++) {
      renderMarkdown(big(i));
      renderMarkdown(big(0)); // used again: stays
      expect(markdownCache.chars()).toBeLessThanOrEqual(CACHE_CHARS);
    }
    expect(markdownCache.has(big(0))).toBe(true);
    expect(markdownCache.has(big(1))).toBe(false);
  });
});

describe("live throttle", () => {
  it("shows a growing text at most once per interval and always ends on the whole of it", () => {
    const t = new LiveThrottle();
    expect(t.take("a", 0)).toEqual({ text: "a", wait: 0 });
    expect(t.take("ab", 10)).toEqual({ text: "a", wait: LIVE_RENDER_MS - 10 });
    expect(t.take("abc", 20)).toEqual({ text: "a", wait: LIVE_RENDER_MS - 20 });
    // The timer the wait asked for draws again: the newest text now.
    expect(t.take("abc", LIVE_RENDER_MS)).toEqual({ text: "abc", wait: 0 });
    expect(t.take("abc", LIVE_RENDER_MS + 1)).toEqual({ text: "abc", wait: 0 });
    // Many deltas: renders are counted by what changed.
    let renders = 0, shown = "abc", text = "abc";
    for (let now = LIVE_RENDER_MS + 2; now < 1000 + LIVE_RENDER_MS; now += 5) {
      text += "x";
      const r = t.take(text, now);
      if (r.text !== shown) renders++;
      shown = r.text;
    }
    expect(renders).toBeLessThanOrEqual(Math.ceil(1000 / LIVE_RENDER_MS) + 1);
    expect(t.take(text, 5000).text).toBe(text);
  });
});
