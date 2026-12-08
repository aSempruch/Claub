import { describe, expect, it } from "vitest";
import { linkWhere, pinnedLinks, withoutLink } from "../src/model/pinned.ts";
import { conversation } from "./fixtures.ts";

const link = (url: string, title: string, at = 1) => ({ url, title, at });

describe("pinned links", () => {
  it("are none from an older server and in the order pinned otherwise", () => {
    expect(pinnedLinks(conversation("c", "t"))).toEqual([]);
    const c = conversation("c", "t", { pinned_links: [link("https://b.example/", "B", 2), link("https://a.example/", "A", 1)] });
    expect(pinnedLinks(c).map((l) => l.title)).toEqual(["B", "A"]);
  });

  it("unpin one: the rest go back as {url, title}", () => {
    const links = [link("https://a.example/", "A"), link("https://b.example/", "B"), link("https://c.example/", "C")];
    expect(withoutLink(links, "https://b.example/")).toEqual([
      { url: "https://a.example/", title: "A" }, { url: "https://c.example/", title: "C" }]);
  });

  it("say where they point: a hosted page here, else host and path", () => {
    expect(linkWhere("https://claub.example/app/pages/abc", "https://claub.example")).toBe("page");
    expect(linkWhere("https://github.com/x/y/pull/1", "https://claub.example")).toBe("github.com/x/y/pull/1");
    expect(linkWhere("https://example.com/", "https://claub.example")).toBe("example.com");
    expect(linkWhere("not a url", "https://claub.example")).toBe("not a url");
  });
});
