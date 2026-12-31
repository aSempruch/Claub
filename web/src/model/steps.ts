// Where a message sent while a turn runs goes: held at the end of the turn until the agent reads it (2.52
// `taken_at`), then between the steps that came before and after it was read, instead of under the message that
// started the turn.
import type { ActivityItem, Conversation, Message } from "@protocol";
import type { LiveTurn } from "../data/store.ts";

export type StepEntry = { kind: "item"; item: ActivityItem; index: number } | { kind: "steer"; message: Message };

/** Prefer confirmed reads, then backend acceptance, then the original send time. */
const joinedAt = (m: Message) => m.taken_at ?? m.accepted_at ?? m.at;

/** The items in order, each steered message before the first item that came after the agent read it, or last. */
export function withSteers(items: ActivityItem[], steers: Message[]): StepEntry[] {
  const out: StepEntry[] = [];
  const left = [...steers].sort((a, b) => joinedAt(a) - joinedAt(b) || a.order - b.order);
  items.forEach((item, index) => {
    while (left.length && joinedAt(left[0]) < item.at) out.push({ kind: "steer", message: left.shift()! });
    out.push({ kind: "item", item, index });
  });
  for (const message of left) out.push({ kind: "steer", message });
  return out;
}

/** Whether the conversation's running turn (queued, working, or its reply still streaming) is drawn. */
export function liveTurnShown(conv: Conversation | undefined, live: LiveTurn | undefined): conv is Conversation {
  return !!conv && (conv.run !== "idle" || !!live?.text);
}

/**
 * The user's messages the running turn has not read yet, oldest first: steered ones without a `taken_at`, and those
 * queued behind it (an agent that takes nothing in mid-turn). They are held at the end of the turn, out of the
 * message list. `Conversation.waiting` says how many there are, so an older server's steers are not held forever.
 */
export function heldMessages(messages: Message[], conv: Conversation | undefined): Message[] {
  if (conv?.run !== "running" || conv.turn_id === null) return [];
  const mine = messages.filter((m) => m.role === "user");
  const waiting = conv.waiting ?? 0;
  const steers = waiting ? mine.filter((m) => m.steered && m.accepted_at == null && m.turn_id === conv.turn_id && (m.taken_at ?? null) === null) : [];
  const behind = Math.max(0, waiting - steers.length);
  const others = mine.filter((m) => !m.steered && m.turn_id !== conv.turn_id);
  const queued = behind ? others.filter((m) => m.turn_id !== null).slice(-behind) : [];
  // Just stored: what its send did (the turn it joins) comes a moment later.
  const last = messages[messages.length - 1];
  const fresh = last && last.turn_id === null && last.client_id !== null && others.includes(last) ? [last] : [];
  return [...steers, ...queued, ...fresh].sort((a, b) => a.order - b.order);
}

/** The steered messages the running turn's live steps draw (so the message list leaves them out). */
export function inlineSteers(messages: Message[], conv: Conversation | undefined, live: LiveTurn | undefined): Message[] {
  if (!liveTurnShown(conv, live)) return [];
  const turn = live?.turn_id ?? conv.turn_id;
  if (!turn) return [];
  const held = heldMessages(messages, conv);
  return messages.filter((m) => m.role === "user" && m.steered && m.turn_id === turn && !held.includes(m));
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
