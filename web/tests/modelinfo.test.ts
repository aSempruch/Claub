import { describe, expect, it } from "vitest";
import { applyPinnedModels, headerModel, pickOrFollow, modelChoiceFor, modelDefaultEffort, modelInfo, modelName, modelProvider, resolveDefaultEffort, shortModelLabel, visibleModels } from "../src/model/modelinfo.ts";
import { NoPersistence } from "../src/data/db.ts";
import { Store } from "../src/data/store.ts";
import { App, MODELS_TTL_MS } from "../src/ui/app.ts";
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
    expect(modelName("gpt-5.5")).toBe("GPT-5.5");
    expect(modelName("gpt-5.3-codex-spark")).toBe("GPT-5.3 Codex Spark");
    expect(modelName("codex/gpt-5.5")).toBe("GPT-5.5");
    expect(modelName("local/qwen4-35b-a3b-iq4xs-108k")).toBe("Qwen4 35B-A3B");
    expect(modelName("local/qwen4-35b-a3b-abliterated-iq4xs-108k")).toBe("Qwen4 35B-A3B ab");
    expect(modelName("local/qwen3.8-27b-q6-mixed-108k")).toBe("Qwen3.8 27B");
    expect(modelName("local/llama-4-8b-q4kxl")).toBe("Llama 4 8B");
    expect(modelProvider("local/qwen4-35b-a3b-iq4xs-108k")).toBe("qwen");
    expect(modelProvider("local/llama-4-8b")).toBe("local");
    expect(modelName("gpt-5")).toBe("GPT-5");
    expect(modelName("opus")).toBe("Opus");
    expect(modelName("opus[1m]")).toBe("Opus");
  });

  it("shows nothing before the first turn or from an older server", () => {
    expect(modelInfo(conversation("c", "t"))).toEqual({ model: null, pct: null, level: "" });
  });

  it("shows the chosen model until the first turn reports one", () => {
    expect(modelInfo(conversation("c", "t", { model_override: "claude-opus-5-5" })).model).toBe("Opus 5.5");
    // picked mid-conversation: the header names it at once, not the last turn's
    expect(modelInfo(conversation("c", "t", { model_override: "claude-opus-5-5", model: "claude-sonnet-5-5" })).model).toBe("Opus 5.5");
    expect(headerModel("opus", "claude-opus-5-5", null)).toBe("claude-opus-5-5");
    expect(headerModel(null, "claude-opus-5-5", "opus[1m]")).toBe("claude-opus-5-5");
    expect(headerModel(null, "gemini-4-neon", "opus")).toBe("opus");
    expect(headerModel(null, "gemini-4-neon", null)).toBe("gemini-4-neon");
    expect(headerModel(null, null, null)).toBe(null);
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

  it("re-orders and marks models when pinned_models changes", () => {
    const raw = [
      { value: "opus", label: "Opus", backend: "claude", pinned: true },
      { value: "sonnet", label: "Sonnet", backend: "claude", pinned: true },
      { value: "gemini-4-neon", label: "Gemini 4 Neon", backend: "agy", pinned: false },
    ];
    const next = applyPinnedModels(raw, ["gemini-4-neon", "opus"]);
    expect(next.map((m) => [m.value, m.pinned])).toEqual([
      ["gemini-4-neon", true],
      ["opus", true],
      ["sonnet", false],
    ]);
    expect(applyPinnedModels(raw, undefined)).toBe(raw);
  });
});

describe("long-lived model catalog cache", () => {
  it("hydrates cached models from persistence and skips network while fresh", async () => {
    let nowSec = 10_000;
    const savedMeta = new Map<string, unknown>();
    const persistence = new (class extends NoPersistence {
      override async load() {
        const snap = await super.load();
        return {
          ...snap,
          models: (savedMeta.get("models") as typeof snap.models) ?? [],
          modelsAt: (savedMeta.get("models_at") as number) ?? 0,
        };
      }
      override setMeta(key?: string, value?: unknown) {
        if (key !== undefined) savedMeta.set(key, value);
      }
    })();

    const first = new Store(persistence, () => nowSec);
    first.setModels(
      [
        { value: "opus", label: "Opus 5.5", backend: "claude", pinned: true },
        { value: "gemini-4-neon", label: "Gemini 4 Neon", backend: "agy", pinned: false },
      ],
      nowSec * 1000,
    );

    const app = new App(persistence);
    app.store.now = () => nowSec;
    app.store.hydrate(await persistence.load());

    let calls = 0;
    app.requests.models = async () => {
      calls++;
      return [{ value: "opus", label: "Opus 5.5", backend: "claude", pinned: true }];
    };

    // Fresh cache: no network request.
    const cached = await app.loadModels();
    expect(cached.map((m) => m.value)).toEqual(["opus", "gemini-4-neon"]);
    expect(calls).toBe(0);

    // Updating settings re-pins cached models immediately without clearing them.
    app.store.applySettings({
      quiet_hours: null,
      escalation: { bubble_to_nag_s: 1, nag_to_call_s: 1, nag_repeat_s: 1, snooze_s: 1, ring_s: 1 },
      default_ceiling: "nag",
      pinned_models: ["gemini-4-neon"],
      seq: 1,
    });
    expect(app.models.map((m) => [m.value, m.pinned])).toEqual([
      ["gemini-4-neon", true],
      ["opus", false],
    ]);

    // After TTL expires, refreshes from server.
    nowSec += MODELS_TTL_MS / 1000 + 1;
    const refreshed = await app.loadModels();
    expect(calls).toBe(1);
    expect(refreshed.map((m) => m.value)).toEqual(["opus"]);
  });
});

describe("per-model default effort (2.27)", () => {
  const efforts = { "gemini-4-neon": "high", opus: "medium" };

  it("matches exact id, variant suffix, and Claude CLI family alias, never agy/", () => {
    expect(modelDefaultEffort("gemini-4-neon", efforts)).toBe("high");
    expect(modelDefaultEffort("opus", efforts)).toBe("medium");
    expect(modelDefaultEffort("opus[1m]", efforts)).toBe("medium");
    expect(modelDefaultEffort("claude-opus-5-5", efforts)).toBe("medium");
    expect(modelDefaultEffort("agy/claude-opus-5-5", efforts)).toBeNull();
    expect(modelDefaultEffort("sonnet", efforts)).toBeNull();
  });

  it("follows precedence between draft model override, topic effort, model default, and instance default", () => {
    // No topic effort: model default beats instance default.
    expect(resolveDefaultEffort({
      topicModel: "claude-opus-5-5",
      resolvedEffort: { value: "xhigh", from: null },
      modelEfforts: efforts,
    })).toBe("medium");
    // Topic sets effort: holds for topic's model, yields to per-model default when draft picks another model.
    expect(resolveDefaultEffort({
      topicModel: "claude-opus-5-5",
      resolvedEffort: { value: "low", from: "t_1" },
      modelEfforts: efforts,
    })).toBe("low");
    expect(resolveDefaultEffort({
      draftModel: "gemini-4-neon",
      topicModel: "claude-opus-5-5",
      resolvedEffort: { value: "low", from: "t_1" },
      modelEfforts: efforts,
    })).toBe("high");
    // Draft picks a model with no per-model default: falls back to topic effort.
    expect(resolveDefaultEffort({
      draftModel: "sonnet",
      topicModel: "claude-opus-5-5",
      resolvedEffort: { value: "low", from: "t_1" },
      modelEfforts: efforts,
    })).toBe("low");
  });
});

describe("modelChoiceFor", () => {
  const catalog = [
    { value: "claude-opus-5-5", label: "Opus 5.5 — For complex work" },
    { value: "sonnet", label: "Sonnet 5" },
    { value: "gemini-4-neon", label: "Gemini 4 Neon" },
  ];
  it("finds the pill of the model a draft will start on", () => {
    expect(modelChoiceFor(catalog, "claude-opus-5-5")).toBe("claude-opus-5-5");
    expect(modelChoiceFor(catalog, "claude-opus-5-5[1m]")).toBe("claude-opus-5-5");
    expect(modelChoiceFor(catalog, "opus")).toBe("claude-opus-5-5");
    expect(modelChoiceFor(catalog, "claude-sonnet-5")).toBe("sonnet");
    expect(modelChoiceFor(catalog, "haiku")).toBeNull();
    expect(modelChoiceFor(catalog, null)).toBeNull();
  });

  it("a pill picks itself, and the default's dashed pill goes back to the default", () => {
    expect(pickOrFollow("sonnet", "opus", false)).toBe("sonnet");
    expect(pickOrFollow("sonnet", "opus", true)).toBe("sonnet");
    expect(pickOrFollow("opus", "opus", true)).toBe(null);
    expect(pickOrFollow("sonnet", null, true)).toBe(null);
    expect(pickOrFollow("sonnet", null, false)).toBe("sonnet");
  });
});

describe("which provider's mark a model pill shows", () => {
  it("knows Claude, Gemini and OpenAI models, through agy and codex too", () => {
    expect(modelProvider("claude-opus-5-5")).toBe("claude");
    expect(modelProvider("claude-opus-4-6[1m]")).toBe("claude");
    expect(modelProvider("opus")).toBe("claude");
    expect(modelProvider("agy/claude-opus-5-5")).toBe("claude");
    expect(modelProvider("gemini-4-neon")).toBe("gemini");
    expect(modelProvider("agy/gemini-4-carbon")).toBe("gemini");
    expect(modelProvider("gpt-6-luna")).toBe("codex");
    expect(modelProvider("codex/gpt-5.6-luna")).toBe("codex");
    expect(modelProvider("agy/gpt-oss-120b")).toBe("codex");
  });
  it("has none for anything else", () => {
    expect(modelProvider("llama-4")).toBeNull();
    expect(modelProvider("")).toBeNull();
  });
});
