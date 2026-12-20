import type { Conversation, ModelOption } from "@protocol";

const EFFORT_WORDS = new Set(["low", "medium", "high", "xhigh", "max"]);

function cap(word: string): string {
  return word.charAt(0).toUpperCase() + word.slice(1);
}

/** A model's id as people say it:
 *  - `claude-opus-5-5` → "Opus 5.5", `claude-sonnet-4-5-20250929` → "Sonnet 4.5"
 *  - `gemini-4-neon` → "Gemini 4 Neon", `gemini-4-hydrogen-low` → "Gemini 4 Hydrogen"
 *  - `agy/claude-opus-5-5` → "Opus 5.5 (agy)"
 *  - `gpt-5.5` → "GPT-5.5", `gpt-5.3-codex-spark` → "GPT-5.3 Codex Spark", `codex/<id>` → the id's name
 *  Anything else is shown as it is. */
/** The Claude CLI's bare family aliases (`opus`), named as the family. */
const CLAUDE_FAMILIES = new Set(["opus", "sonnet", "haiku", "fable"]);

export function modelName(id: string): string {
  if (id.startsWith("agy/")) {
    const inner = id.slice(4);
    if (!inner) return id;
    const named = modelName(inner);
    return inner.startsWith("gemini-") ? named : `${named} (agy)`;
  }
  if (id.startsWith("codex/")) return id.length > 6 ? modelName(id.slice(6)) : "Codex";
  if (id.startsWith("local/")) return localModelName(id.slice(6));
  if (id.startsWith("gpt-")) {
    const [version, ...rest] = id.slice(4).split("-");
    return [`GPT-${version}`, ...rest.map(cap)].join(" ");
  }
  const parts = id.replace(/\[.*\]$/, "").split("-").filter((p) => !/^\d{8}$/.test(p));
  if (parts.length === 1 && CLAUDE_FAMILIES.has(parts[0])) return cap(parts[0]);
  if (parts[0] === "claude" && parts.length >= 2) {
    const trimmed = parts.slice(1).filter((p, i, arr) => !(i === arr.length - 1 && EFFORT_WORDS.has(p)));
    const words = trimmed.filter((p) => !/^\d+$/.test(p));
    const nums = trimmed.filter((p) => /^\d+$/.test(p));
    if (words.length !== 1) return id;
    const family = cap(words[0]);
    return nums.length ? `${family} ${nums.join(".")}` : family;
  }
  if (parts[0] === "gemini" && parts.length >= 2) {
    const rest = parts.slice(1);
    if (rest.length > 1 && EFFORT_WORDS.has(rest[rest.length - 1])) rest.pop();
    if (rest[0] === "pro" && rest[1] === "orchestrator") {
      const tier = rest[2] ? ` (${cap(rest[2])})` : "";
      return `Orchestrator${tier}`;
    }
    const out: string[] = ["Gemini"];
    for (let i = 0; i < rest.length; i++) {
      if (/^\d+$/.test(rest[i]) && i + 1 < rest.length && /^\d+$/.test(rest[i + 1])) {
        out.push(`${rest[i]}.${rest[i + 1]}`);
        i++;
      } else if (/^\d+$/.test(rest[i])) {
        out.push(rest[i]);
      } else {
        out.push(cap(rest[i]));
      }
    }
    return out.join(" ");
  }
  return id;
}

/** Quantization and context words of a local model's id, which its name leaves out (`iq4xs`, `q6`, `108k`). */
const LOCAL_NOISE = /^(i?q\d\w*|mixed|cache|\d+k|gguf|ud|f16|bf16|fp\d+)$/i;

/**
 * A local model's name from its server id (2.42), the same on Android: `qwen4-35b-a3b-iq4xs-108k` is
 * "Qwen4 35B-A3B", `qwen4-35b-a3b-abliterated-iq4xs-108k` "Qwen4 35B-A3B ab", `qwen3.8-27b-q6-mixed-108k`
 * "Qwen3.8 27B". The first word is capitalized, sizes are upper-cased (an active size joins its total with "-"),
 * `abliterated` is "ab", quantization and context words go.
 */
export function localModelName(id: string): string {
  const parts = id.split("-").filter((p) => p && !LOCAL_NOISE.test(p));
  if (!parts.length) return id;
  const out: string[] = [cap(parts[0])];
  for (const p of parts.slice(1)) {
    if (/^a\d+(\.\d+)?b$/i.test(p) && /B$/.test(out[out.length - 1])) out[out.length - 1] += `-${p.toUpperCase()}`;
    else if (/^\d+(\.\d+)?[bm]$/i.test(p)) out.push(p.toUpperCase());
    else if (/^abliterated$/i.test(p)) out.push("ab");
    else out.push(p);
  }
  return out.join(" ");
}

/**
 * Whose model *id* is, as the usage meter's provider keys: `claude` (Claude, also through agy), `gemini`, or `codex`
 * (OpenAI's GPT models, through Codex or agy); a local model (2.42) is `qwen` for a Qwen and `local` otherwise.
 * Null for anything else. Model pills show that provider's mark.
 */
export function modelProvider(id: string): "claude" | "gemini" | "codex" | "qwen" | "local" | null {
  if (id.startsWith("local/")) return /^qwen/i.test(id.slice(6)) ? "qwen" : "local";
  const bare = id.replace(/^agy\//, "");
  if (bare.startsWith("codex/") || bare === "codex" || bare.startsWith("gpt-")) return "codex";
  if (bare.startsWith("gemini-")) return "gemini";
  if (bare.startsWith("claude-") || CLAUDE_FAMILIES.has(bare.replace(/\[.*\]$/, ""))) return "claude";
  return null;
}

/**
 * Look up a per-model default effort level (protocol 2.27), matching the server's `model_default_effort`:
 * exact match, then stripping any `[variant]` suffix, then the Claude CLI family alias for bare `claude-*` ids.
 */
export function modelDefaultEffort(
  model: string | null | undefined,
  modelEfforts: Record<string, string> | null | undefined,
): string | null {
  if (!model || !modelEfforts) return null;
  if (modelEfforts[model]) return modelEfforts[model];
  const base = model.replace(/\[.*\]$/, "");
  if (modelEfforts[base]) return modelEfforts[base];
  if (base.startsWith("claude-")) {
    const parts = base.split("-").slice(1).filter((p) => !/^\d{8}$/.test(p));
    if (parts.length > 1 && EFFORT_WORDS.has(parts[parts.length - 1])) parts.pop();
    const words = parts.filter((p) => p && !/^\d+$/.test(p));
    if (words.length === 1 && modelEfforts[words[0]]) return modelEfforts[words[0]];
  }
  return null;
}

/**
 * Effective default effort for a draft or conversation without its own `effort_override`,
 * matching the server's `resolve_effort`:
 * 1. Per-model default when the conversation overrides the model
 * 2. Topic's own/inherited effort (`topicEffortFrom !== null`)
 * 3. Per-model default for the effective model
 * 4. Instance default (`topicEffortFrom === null`)
 */
export function resolveDefaultEffort(opts: {
  draftModel?: string | null;
  topicModel?: string | null;
  resolvedEffort?: { value: unknown; from: string | null } | null;
  modelEfforts?: Record<string, string> | null;
}): string | null {
  const draftModel = opts.draftModel?.trim() || null;
  const effectiveModel = draftModel || opts.topicModel || null;
  const perModel = modelDefaultEffort(effectiveModel, opts.modelEfforts);
  if (draftModel && perModel) return perModel;
  const effortVal = typeof opts.resolvedEffort?.value === "string" ? opts.resolvedEffort.value : null;
  const topicEffort = opts.resolvedEffort?.from ? effortVal : null;
  if (topicEffort) return topicEffort;
  if (perModel) return perModel;
  return effortVal;
}

/**
 * Re-orders and marks *list* with *pinned* first (in *pinned*'s order), matching the server's `with_pins`.
 * Leaves *list* untouched when *pinned* is absent (an older server that does not pin models).
 */
export function applyPinnedModels(list: ModelOption[], pinned: readonly string[] | null | undefined): ModelOption[] {
  if (!pinned || !list.length) return list;
  const rank = new Map(pinned.map((v, i) => [v, i]));
  const first = list.filter((m) => rank.has(m.value)).sort((a, b) => rank.get(a.value)! - rank.get(b.value)!);
  const rest = list.filter((m) => !rank.has(m.value));
  return [
    ...first.map((m) => ({ ...m, pinned: true })),
    ...rest.map((m) => ({ ...m, pinned: false })),
  ];
}

/**
 * Which model pills a picker shows (2.24): the pinned ones, plus the current choice when it is not
 * pinned; `more` counts the ones behind the "More" toggle. Expanded, or when the server pins none
 * (older than 2.24), every model shows.
 */
export function visibleModels<M extends { value: string; pinned?: boolean }>(
  list: M[], current: string | null, expanded: boolean,
): { shown: M[]; more: number } {
  if (expanded || !list.some((m) => m.pinned)) return { shown: list, more: 0 };
  const shown = list.filter((m) => m.pinned || m.value === current);
  return { shown, more: list.length - shown.length };
}

/**
 * The pill in *list* for *model* (the model a draft will start on): its exact value, then without a
 * `[variant]` suffix, then the same name (`claude-opus-5-5` is the "Opus 5.5" pill), then a bare Claude
 * family alias (`opus`) as that family's first pill. Null when none matches.
 */
export function modelChoiceFor(list: { value: string; label: string }[], model: string | null | undefined): string | null {
  const id = model?.trim();
  if (!id) return null;
  const exact = list.find((m) => m.value === id);
  if (exact) return exact.value;
  const base = id.replace(/\[.*]$/, "");
  const bare = list.find((m) => m.value === base);
  if (bare) return bare.value;
  const name = modelName(base);
  const named = list.find((m) => shortModelLabel(m) === name || modelName(m.value) === name);
  if (named) return named.value;
  if (/^[a-z]+$/i.test(base)) return list.find((m) => m.value.startsWith(`claude-${base}-`))?.value ?? null;
  return null;
}

/** Short pill label for a `ModelOption` from `GET /models`. */
export function shortModelLabel(option: { value: string; label: string }): string {
  const head = option.label.split(" — ")[0]?.trim();
  return head || modelName(option.value);
}

/**
 * What the conversation's top bar says (2.17): the model its next turn runs on ([headerModel]) and how full the
 * context is.
 */
export function modelInfo(c: Conversation, topicModel?: string | null): { model: string | null; pct: number | null; level: "" | "warn" | "high" } {
  const raw = headerModel(c.model_override, c.model, topicModel);
  const model = raw ? modelName(raw) : null;
  const pct = typeof c.context_pct === "number" ? Math.round(c.context_pct) : null;
  const level = pct === null ? "" : pct >= 90 ? "high" : pct >= 75 ? "warn" : "";
  return { model, pct, level };
}

/**
 * The model the top bar names: what its next turn runs on, its own *override* or else its topic's *topicModel*
 * (a model picked mid-conversation shows at once, not after the next turn). When that is the model the last turn
 * ran on (*lastTurn*, `claude-opus-5-5` for `opus`), the last turn's exact id is named. With neither, the last turn's.
 */
export function headerModel(override: string | null | undefined, lastTurn: string | null | undefined, topicModel: string | null | undefined): string | null {
  const next = override?.trim() || topicModel?.trim() || null;
  if (!next) return lastTurn || null;
  return lastTurn && sameModel(next, lastTurn) ? lastTurn : next;
}

/** Whether two model ids name the same model: equal less any `[variant]`, by name, or a family alias (`opus`) and its id. */
export function sameModel(a: string, b: string): boolean {
  const x = a.replace(/\[.*]$/, ""), y = b.replace(/\[.*]$/, "");
  if (x === y || modelName(x) === modelName(y)) return true;
  const alias = (f: string, id: string) => /^[a-z]+$/i.test(f) && id.startsWith(`claude-${f}-`);
  return alias(x, y) || alias(y, x);
}

/** The effort a call runs on when its conversation names none (2.38): a voice copy answers fast. */
export const VOICE_EFFORT = "medium";

/**
 * What a click on a model or effort pill sets: null (follow the default) on the default's own pill (*fallback*,
 * shown dashed), else *value*. With no default pill, the chosen one clicked again is the way back.
 */
export function pickOrFollow(value: string, fallback: string | null | undefined, chosen: boolean): string | null {
  return value === fallback || (!fallback && chosen) ? null : value;
}
