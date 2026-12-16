import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { decode, type Subagent } from "@protocol";
import { Api, ApiError } from "../src/data/api.ts";
import { NoPersistence } from "../src/data/db.ts";
import { Requests } from "../src/data/requests.ts";
import { Store } from "../src/data/store.ts";
import { taskKind } from "../src/model/background.ts";
import { SUBAGENT_WORDS, subagentIn, subagentOf, subagentRanFor } from "../src/model/subagent.ts";
import { message } from "./fixtures.ts";

const example = (name: string) => JSON.parse(readFileSync(new URL(`../../protocol/v2/examples/${name}`, import.meta.url), "utf8"));

const card = (extra: Partial<Subagent> = {}): Subagent =>
  ({ id: "c_sub", description: "Audit the dependencies", model: "gemini-4-neon", status: "running", started_at: 1000, ended_at: null, summary: null, ...extra });
const notice = (id: string, order: number, subagent: Subagent | null) =>
  message(id, "c1", order, { role: "notice", kind: "subagent", text: "Subagent “Audit the dependencies” running", subagent });

describe("a subagent's card", () => {
  it("comes on a subagent notice as the protocol's example has it", () => {
    const m = decode("Message", example("Message.7.json"));
    expect(m.kind).toBe("subagent");
    expect(subagentOf(m)).toMatchObject({ id: "c_01JFSUB0AUDIT", status: "running", model: "gemini-4-neon" });
  });

  it("is none on other messages and on a notice that carries none", () => {
    expect(subagentOf(message("m", "c1", 1))).toBeNull();
    expect(subagentOf(notice("m", 1, null))).toBeNull();
    expect(subagentOf(message("m", "c1", 1, { kind: "note", subagent: card() }))).toBeNull();
  });

  it("says where it is in a word and how long it ran", () => {
    expect(Object.values(SUBAGENT_WORDS)).toEqual(["running", "done", "failed", "stopped", "interrupted"]);
    expect(subagentRanFor(card(), 1042)).toBe("42s");
    expect(subagentRanFor(card({ status: "completed", ended_at: 1720 }), 9999)).toBe("12m");
  });

  it("is found by its id among a conversation's messages, newest first", () => {
    const list = [notice("a", 1, card({ id: "x" })), message("t", "c1", 2), notice("b", 3, card({ status: "completed" }))];
    expect(subagentIn(list, "c_sub")?.status).toBe("completed");
    expect(subagentIn(list, "x")?.id).toBe("x");
    expect(subagentIn(list, "nope")).toBeNull();
  });

  it("is a subagent among the background tasks", () => {
    expect(taskKind("subagent")).toBe("subagent");
  });
});

describe("reading a subagent's transcript", () => {
  function rig(status: number, body: unknown) {
    const paths: string[] = [];
    const api = new Api("/app/v2", async (input) => {
      paths.push(new URL(input, "http://x").pathname);
      return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    });
    return { requests: new Requests(new Store(new NoPersistence()), api), paths };
  }

  it("gets its card and messages", async () => {
    const r = rig(200, example("SubagentTranscript.1.json"));
    const t = await r.requests.subagent("c_01JD0000ROTH", "c_01JFSUB0AUDIT");
    expect(r.paths).toEqual(["/app/v2/conversations/c_01JD0000ROTH/subagents/c_01JFSUB0AUDIT"]);
    expect(t.subagent.id).toBe("c_01JFSUB0AUDIT");
    expect(t.messages.map((m) => m.role)).toEqual(expect.arrayContaining(["user", "agent"]));
  });

  it("fails as not found once it expired", async () => {
    const r = rig(404, { error: "not_found", message: "That subagent is not there (any more)." });
    const e = await r.requests.subagent("c1", "c_gone").catch((e) => e);
    expect(e).toBeInstanceOf(ApiError);
    expect(e.status).toBe(404);
  });
});
