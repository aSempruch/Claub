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

/** The steered messages the running turn's live steps draw (so the message list leaves them out). */
export function inlineSteers(messages: Message[], conv: Conversation | undefined, live: LiveTurn | undefined): Message[] {
  if (!conv || !live || (conv.run === "idle" && !live.text)) return [];
  return messages.filter((m) => m.role === "user" && m.steered && m.turn_id === live.turn_id);
}

/** A finished turn's steered messages, for its unfolded steps. */
export function turnSteers(messages: Message[], turnId: string | null): Message[] {
  return turnId === null ? [] : messages.filter((m) => m.role === "user" && m.steered && m.turn_id === turnId);
}
