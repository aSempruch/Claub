import { describe, expect, it, vi } from "vitest";
import { claubLink, LinkTitles, TITLE_RETRY_MS, TITLE_TTL_MS, type ClaubLink } from "../src/model/links.ts";

const HOME = "https://claub.example.com";
const flush = () => new Promise((r) => setTimeout(r, 0));

describe("claubLink", () => {
  it("knows this instance's pages, conversations and topics", () => {
    expect(claubLink(`${HOME}/app/pages/3f0b-11`, HOME)).toEqual({ kind: "page", id: "3f0b-11" });
    expect(claubLink(`${HOME}/app/pages/3f0b-11?a=1#slide-2`, HOME)).toEqual({ kind: "page", id: "3f0b-11" });
    expect(claubLink(`${HOME}/#/c/c_1`, HOME)).toEqual({ kind: "conversation", id: "c_1" });
    expect(claubLink(`${HOME}/#/t/main`, HOME)).toEqual({ kind: "topic", id: "main" });
  });
  it("leaves every other URL alone", () => {
    for (const url of ["https://other.example.com/app/pages/1", `${HOME}/`, `${HOME}/app/pages/`, `${HOME}/app/pages/v/tok/index.html`,
      `${HOME}/app/pages/wrapper.js`, `${HOME}/x#/c/c_1`, "/app/pages/1", "not a url"]) expect(claubLink(url, HOME), url).toBeNull();
  });
});

describe("LinkTitles", () => {
  const page: ClaubLink = { kind: "page", id: "p" };
  it("asks once for many links and tells each when it is known", async () => {
    const load = vi.fn(async () => "Deck" as string | null), changed = vi.fn();
    const titles = new LinkTitles(() => null, load);
    expect(titles.title(page, changed)).toBeNull();
    expect(titles.title(page, changed)).toBeNull();
    await flush();
    expect(load).toHaveBeenCalledTimes(1);
    expect(changed).toHaveBeenCalledTimes(2);
    expect(titles.title(page, changed)).toBe("Deck");
  });
  it("uses what is synced without asking", () => {
    const load = vi.fn(async () => null);
    expect(new LinkTitles(() => "Plan", load).title({ kind: "conversation", id: "c" }, () => undefined)).toBe("Plan");
    expect(load).not.toHaveBeenCalled();
  });
  it("keeps a missing one a URL, retries a failure soon, and follows a new title keeping the old meanwhile", async () => {
    let now = 0;
    const load = vi.fn<() => Promise<string | null>>(), changed = vi.fn();
    const titles = new LinkTitles(() => null, load, () => now);
    load.mockRejectedValueOnce(new Error("offline"));
    titles.title(page, changed); await flush();
    titles.title(page, changed);
    expect(load).toHaveBeenCalledTimes(1);
    now += TITLE_RETRY_MS + 1;
    load.mockResolvedValueOnce("Old");
    titles.title(page, changed); await flush();
    now += TITLE_TTL_MS + 1;
    load.mockResolvedValueOnce("New");
    expect(titles.title(page, changed)).toBe("Old");
    await flush();
    expect(titles.title(page, changed)).toBe("New");
    now += TITLE_TTL_MS + 1;
    load.mockResolvedValueOnce(null);
    titles.title(page, changed); await flush();
    expect(titles.title(page, changed)).toBeNull();
    expect(load).toHaveBeenCalledTimes(4);
  });
});
