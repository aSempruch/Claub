import type { Conversation } from "@protocol";

/** A model's id as people say it: `claude-opus-5-5` → "Opus 5.5", `claude-sonnet-4-5-20250929` → "Sonnet 4.5",
 *  `claude-3-5-haiku-20241022` → "Haiku 3.5"; anything else is shown as it is. */
export function modelName(id: string): string {
  const parts = id.replace(/\[.*\]$/, "").split("-").filter((p) => !/^\d{8}$/.test(p));
  if (parts[0] !== "claude" || parts.length < 2) return id;
  const words = parts.slice(1).filter((p) => !/^\d+$/.test(p));
  const nums = parts.slice(1).filter((p) => /^\d+$/.test(p));
  if (words.length !== 1) return id;
  const family = words[0].charAt(0).toUpperCase() + words[0].slice(1);
  return nums.length ? `${family} ${nums.join(".")}` : family;
}

/** What the conversation's top bar says about its last turn (2.17): the model and how full the context is. */
export function modelInfo(c: Conversation): { model: string | null; pct: number | null; level: "" | "warn" | "high" } {
  const model = c.model ? modelName(c.model) : null;
  const pct = typeof c.context_pct === "number" ? Math.round(c.context_pct) : null;
  const level = pct === null ? "" : pct >= 90 ? "high" : pct >= 75 ? "warn" : "";
  return { model, pct, level };
}
