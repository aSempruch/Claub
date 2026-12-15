// Where a steered message goes among a turn's steps: it joined the turn while it ran, so it is drawn
// between the steps that came before and after it instead of under the message that started the turn.
import type { ActivityItem, Conversation, Message } from "@protocol";
import type { LiveTurn } from "../data/store.ts";

export type StepEntry = { kind: "item"; item: ActivityItem; index: number } | { kind: "steer"; message: Message };

/** The items in order, each steered message before the first item that came after it (by `at`), or last. */
export function withSteers(items: ActivityItem[], steers: Message[]): StepEntry[] {
  const out: StepEntry[] = [];
  const left = [...steers].sort((a, b) => a.at - b.at || a.order - b.order);
  items.forEach((item, index) => {
    while (left.length && left[0].at < item.at) out.push({ kind: "steer", message: left.shift()! });
    out.push({ kind: "item", item, index });
  });
  for (const message of left) out.push({ kind: "steer", message });
  return out;
}

/** Whether the conversation's running turn (queued, working, or its reply still streaming) is drawn. */
export function liveTurnShown(conv: Conversation | undefined, live: LiveTurn | undefined): conv is Conversation {
  return !!conv && (conv.run !== "idle" || !!live?.text);
}

/** The steered messages the running turn's live steps draw (so the message list leaves them out). */
export function inlineSteers(messages: Message[], conv: Conversation | undefined, live: LiveTurn | undefined): Message[] {
  if (!live || !liveTurnShown(conv, live)) return [];
  return messages.filter((m) => m.role === "user" && m.steered && m.turn_id === live.turn_id);
}

/** A finished turn's steered messages, for its unfolded steps. */
export function turnSteers(messages: Message[], turnId: string | null): Message[] {
  return turnId === null ? [] : messages.filter((m) => m.role === "user" && m.steered && m.turn_id === turnId);
}

export type ToolCategory = "mcp" | "file" | "search" | "edit" | "web" | "terminal";

/** Icon family for a tool activity item, matching the Android timeline rail. */
export function toolCategory(item: ActivityItem): ToolCategory {
  if (item.server) return "mcp";
  const name = (item.tool ?? item.label ?? "").toLowerCase();
  if (name === "read" || name === "read_file" || name === "notebookread" || name === "download") return "file";
  if (name === "grep" || name === "glob" || name === "websearch" || name === "search" || name === "search_files" || name === "find_files" || name === "list_directory" || name === "list") return "search";
  if (name === "edit" || name === "write" || name === "multiedit" || name === "notebookedit" || name === "edit_file" || name === "write_file") return "edit";
  if (name === "webfetch" || name.startsWith("browser_")) return "web";
  return "terminal";
}

/** Span across a turn's recorded activity items in whole seconds, or null if under 1 s. */
export function stepsSpanSeconds(items: ActivityItem[]): number | null {
  if (items.length < 2) return null;
  const span = Math.round(items[items.length - 1].at - items[0].at);
  return span >= 1 ? span : null;
}
