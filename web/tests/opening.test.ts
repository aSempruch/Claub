import { describe, expect, it } from "vitest";
import { replyToStartAt } from "../src/model/opening.ts";
import { conversation, message } from "./fixtures.ts";

describe("where an opened conversation starts", () => {
  const asked = message("m1", "c1", 1, { role: "user", at: 100 });
  const reply = message("m2", "c1", 2, { role: "agent", at: 200 });
  const all = [asked, reply];
  const conv = (extra = {}) => conversation("c1", "t1", { run: "idle", last_message: reply, read_through: "m1", ...extra });
  const opening = { convId: "c1", at: 300, readThrough: "m1" };

  it("is the last reply when it waited unread", () => {
    expect(replyToStartAt(all, conv(), opening)).toBe("m2");
    expect(replyToStartAt(all, conv(), { ...opening, readThrough: null })).toBe("m2");
    expect(replyToStartAt([...all, message("m3", "c1", 3, { role: "notice", at: 210 })], conv({ last_message: { id: "m3" } }), opening)).toBe("m2");
  });

  it("is the end when it was read, a turn runs, or it came while on screen", () => {
    expect(replyToStartAt(all, conv(), { ...opening, readThrough: "m2" })).toBeNull();
    expect(replyToStartAt(all, conv({ run: "running" }), opening)).toBeNull();
    expect(replyToStartAt(all, conv(), { ...opening, at: 150 })).toBeNull();
  });

  it("is the end when Alan wrote last, or the newest messages are not here yet", () => {
    const more = message("m3", "c1", 3, { role: "user", at: 250 });
    expect(replyToStartAt([...all, more], conv({ last_message: more }), opening)).toBeNull();
    expect(replyToStartAt(all, conv({ last_message: more }), opening)).toBeNull();
  });
});
