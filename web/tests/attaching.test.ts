import { describe, expect, it } from "vitest";
import type { Attachment } from "@protocol";
import { Attaching, pastesFiles, sizeText } from "../src/model/attaching.ts";

const limits = { upload_bytes: 100, message_files: 3, message_bytes: 150 };
const file = (name: string, size: number) => new File([new Uint8Array(size)], name);
const settle = () => new Promise((r) => setTimeout(r, 0));

function rig(fail = new Set<string>()) {
  const uploaded: string[] = [];
  let changes = 0;
  const a = new Attaching(async (_f, name) => {
    uploaded.push(name);
    if (fail.has(name)) throw new Error("The server said no.");
    return { id: `up-${name}`, name, mime: "text/plain", size: 1 } as Attachment;
  }, () => limits, () => changes++);
  return { a, uploaded, changes: () => changes };
}

describe("attaching", () => {
  it("uploads each file as it is picked; the send waits until none is uploading", async () => {
    const r = rig();
    r.a.add("c1", [file("a.txt", 10), file("b.txt", 20)]);
    expect(r.a.of("c1").map((p) => p.state)).toEqual(["uploading", "uploading"]);
    expect(r.a.settled("c1")).toBe(false);
    await settle();
    expect(r.a.settled("c1")).toBe(true);
    expect(r.a.ready("c1").map((x) => x.id)).toEqual(["up-a.txt", "up-b.txt"]);
    expect(r.a.ready("c2")).toEqual([]);
    r.a.clear("c1");
    expect(r.a.of("c1")).toEqual([]);
  });

  it("refuses files over the limits without uploading them, and leaves failed ones out of the send", async () => {
    const r = rig(new Set(["bad.txt"]));
    r.a.add("c1", [file("big.bin", 101), file("a", 60), file("b", 60), file("c", 40), file("d", 1)]);
    r.a.add("c2", [file("bad.txt", 10)]);
    await settle();
    expect(r.a.of("c1").map((p) => [p.name, p.state, p.error])).toEqual([
      ["big.bin", "failed", "Over 100 B."],
      ["a", "ready", null],
      ["b", "ready", null],
      ["c", "failed", "A message takes at most 150 B of files."],
      ["d", "ready", null],
    ]);
    expect(r.a.of("c2").map((p) => [p.state, p.error])).toEqual([["failed", "The server said no."]]);
    expect(r.uploaded).toEqual(["a", "b", "d", "bad.txt"]);
    r.a.add("c1", [file("e", 1)]);
    expect(r.a.of("c1").at(-1)!.error).toBe("A message takes at most 3 files.");
    expect(r.a.ready("c1").map((x) => x.name)).toEqual(["a", "b", "d"]);
    expect(r.a.ready("c2")).toEqual([]);
  });

  it("forgets an upload removed before it finished", async () => {
    const r = rig();
    r.a.add("c1", [file("a.txt", 1)]);
    r.a.remove("c1", r.a.of("c1")[0].key);
    await settle();
    expect(r.a.of("c1")).toEqual([]);
  });

  it("writes sizes the short way", () => {
    expect([sizeText(512), sizeText(2048), sizeText(1.5 * 1024 * 1024), sizeText(20 * 1024 * 1024)]).toEqual(["512 B", "2 KB", "1.5 MB", "20 MB"]);
  });
});

describe("pastesFiles", () => {
  it("attaches a paste with no text, such as a screenshot", () => {
    expect(pastesFiles("", ["image.png"])).toBe(true);
    expect(pastesFiles("  \n", ["image.png"])).toBe(true);
  });
  it("pastes the text when an app puts a picture of it beside it (Excel, Word, Notes, Slack)", () => {
    expect(pastesFiles("Q3 totals\t12\t40", ["image.png"])).toBe(false);
    expect(pastesFiles("hello pasted", ["image.png"])).toBe(false);
  });
  it("attaches files copied in Finder, whose text is only their names", () => {
    expect(pastesFiles("notes.txt", ["notes.txt"])).toBe(true);
    expect(pastesFiles("a.png\nb.pdf", ["a.png", "b.pdf"])).toBe(true);
    expect(pastesFiles("a.png b.pdf", ["a.png", "b.pdf"])).toBe(true);
  });
  it("is the text when there are no files", () => {
    expect(pastesFiles("hi", [])).toBe(false);
  });
});
