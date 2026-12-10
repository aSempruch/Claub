import { describe, expect, it } from "vitest";
import { modelInfo, modelName, shortModelLabel, visibleModels } from "../src/model/modelinfo.ts";
import { conversation } from "./fixtures.ts";

describe("the model and context in a conversation's top bar", () => {
  it("names models as people say them", () => {
    expect(modelName("claude-opus-5-5")).toBe("Opus 5.5");
    expect(modelName("claude-sonnet-4-5-20250929")).toBe("Sonnet 4.5");
    expect(modelName("claude-3-5-haiku-20241022")).toBe("Haiku 3.5");
    expect(modelName("claude-fable-5-2")).toBe("Fable 5.2");
    expect(modelName("claude-opus-4-6[1m]")).toBe("Opus 4.6");
    expect(modelName("gemini-4-neon")).toBe("Gemini 4 Neon");
    expect(modelName("gemini-4-hydrogen-low")).toBe("Gemini 4 Hydrogen");
    expect(modelName("gemini-3-1-pro")).toBe("Gemini 3.1 Pro");
    expect(modelName("gemini-pro-orchestrator-neon")).toBe("Orchestrator (Neon)");
    expect(modelName("agy/claude-opus-5-5")).toBe("Opus 5.5 (agy)");
    expect(modelName("agy/gemini-4-carbon")).toBe("Gemini 4 Carbon");
    expect(modelName("gpt-5")).toBe("gpt-5");
  });

  it("shows nothing before the first turn or from an older server", () => {
    expect(modelInfo(conversation("c", "t"))).toEqual({ model: null, pct: null, level: "" });
  });

  it("shows the chosen model until the first turn reports one", () => {
    expect(modelInfo(conversation("c", "t", { model_override: "claude-opus-5-5" })).model).toBe("Opus 5.5");
    expect(modelInfo(conversation("c", "t", { model_override: "claude-opus-5-5", model: "claude-sonnet-5-5" })).model).toBe("Sonnet 5.5");
  });

  it("rounds the context and warns as it fills", () => {
    expect(modelInfo(conversation("c", "t", { model: "claude-opus-5-5", context_pct: 41.6 })))
      .toEqual({ model: "Opus 5.5", pct: 42, level: "" });
    expect(modelInfo(conversation("c", "t", { context_pct: 80 })).level).toBe("warn");
    expect(modelInfo(conversation("c", "t", { context_pct: 93 })).level).toBe("high");
  });

  it("formats short pill labels from catalog options", () => {
    expect(shortModelLabel({ value: "opus", label: "Opus 5.5 — For complex work and everyday tasks" })).toBe("Opus 5.5");
    expect(shortModelLabel({ value: "gemini-4-neon", label: "Gemini 4 Neon" })).toBe("Gemini 4 Neon");
    expect(shortModelLabel({ value: "gemini-4-carbon", label: "" })).toBe("Gemini 4 Carbon");
  });
});

describe("which model pills a picker shows", () => {
  const list = [
    { value: "opus", pinned: true }, { value: "sonnet", pinned: true }, { value: "gemini-4-neon", pinned: true },
    { value: "haiku", pinned: false }, { value: "gemini-4-carbon", pinned: false },
  ];
  const values = (r: { shown: { value: string }[] }) => r.shown.map((m) => m.value);

  it("shows the pinned ones and counts the rest behind More", () => {
    const r = visibleModels(list, null, false);
    expect(values(r)).toEqual(["opus", "sonnet", "gemini-4-neon"]);
    expect(r.more).toBe(2);
  });

  it("keeps an unpinned current choice in view", () => {
    const r = visibleModels(list, "haiku", false);
    expect(values(r)).toEqual(["opus", "sonnet", "gemini-4-neon", "haiku"]);
    expect(r.more).toBe(1);
  });

  it("shows everything expanded, or when the server pins nothing", () => {
    expect(values(visibleModels(list, null, true))).toHaveLength(5);
    const old = [{ value: "opus" }, { value: "haiku" }];
    expect(visibleModels(old, null, false)).toEqual({ shown: old, more: 0 });
  });
});
