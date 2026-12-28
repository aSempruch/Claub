import { describe, expect, it } from "vitest";
import { backgroundLine, backgroundTasks, ranFor, taskFullText, taskKind } from "../src/model/background.ts";
import { conversationMark, isWorking, recent, running, type Data } from "../src/model/tree.ts";
import { conversation } from "./fixtures.ts";

const task = (id: string, started_at: number, extra: Partial<{ description: string; kind: string }> = {}) =>
  ({ id, description: id, kind: "local_bash", started_at, ...extra });

describe("background tasks", () => {
  it("are none from an older server and oldest first otherwise", () => {
    expect(backgroundTasks(conversation("c", "t"))).toEqual([]);
    const c = conversation("c", "t", { background_tasks: [task("b", 200), task("a", 100)] });
    expect(backgroundTasks(c).map((t) => t.id)).toEqual(["a", "b"]);
  });

  it("read as one task with its time, or a count with the oldest's", () => {
    const one = conversation("c", "t", { background_tasks: [task("npm run dev", 1000)] });
    expect(backgroundLine(one, 1000 + 725)).toBe("1 in background · 12m");
    const two = conversation("c", "t", { background_tasks: [task("a", 1000), task("b", 5000)] });
    expect(backgroundLine(two, 1000 + 7500)).toBe("2 in background · 2h 05m");
    expect(backgroundLine(conversation("c", "t"), 0)).toBeNull();
  });

  it("name their kind in a word and their time coarsely", () => {
    expect(["local_bash", "local_agent", "monitor_mcp", "local_workflow", "phone_call", "dream"].map(taskKind))
      .toEqual(["command", "agent", "monitor", "workflow", "phone call", "task"]);
    expect([42, 60, 3599, 3600, 7260].map(ranFor)).toEqual(["42s", "1m", "59m", "1h 00m", "2h 01m"]);
  });

  it("mark an idle conversation as running", () => {
    const c = conversation("c", "t", { bucket: "running", background_tasks: [task("a", 1)] });
    expect(conversationMark(c)).toEqual({ mark: "running", count: 0, at: null, queued: false });
  });

  it("mark a turn whose mid-turn reply is unread as running, as its bucket says (2026-12-12)", () => {
    const c = conversation("c", "t", { bucket: "running", attention: "needs_you", run: "running" });
    expect(conversationMark(c)).toEqual({ mark: "running", count: 0, at: null, queued: false });
  });
});

describe("a conversation that needs Alan while it works", () => {
  const needsAndWorking = conversation("w", "t", {
    bucket: "needs_you", attention: "needs_you", live: true, run: "idle", background_tasks: [task("a", 1)],
  });
  const needsOnly = conversation("n", "t", { bucket: "needs_you", attention: "needs_you", live: true });
  const data = { conversations: new Map([["w", needsAndWorking], ["n", needsOnly]]) } as unknown as Data;

  it("is in Recent with the rest, and among what runs", () => {
    expect(running(data).map((c) => c.id)).toEqual(["w"]);
    expect(recent(data).shown.map((c) => c.id).sort()).toEqual(["n", "w"]);
    expect(isWorking(needsAndWorking) && !isWorking(needsOnly)).toBe(true);
  });
});

describe("a background task opened (2.34)", () => {
  it("shows its whole command or prompt, else its words", () => {
    const t = { id: "b1", description: "Run the tests", kind: "local_bash", started_at: 0 };
    expect(taskFullText({ ...t, detail: "cd bot && uv run pytest -q" })).toBe("cd bot && uv run pytest -q");
    expect(taskFullText({ ...t, detail: null })).toBe("Run the tests");
    expect(taskFullText(t)).toBe("Run the tests");
  });
});
