// Subagents (2.35): background agents a conversation's agent starts, each in a hidden conversation. Its card is a
// `subagent` notice in the conversation that started it; the same message comes again (a new seq) as it moves on.
import type { Message, Subagent, SubagentStatus } from "@protocol";
import { ranFor } from "./background.ts";

/** A card's status in a word or two, as the card and the transcript's header show it. */
export const SUBAGENT_WORDS: Record<SubagentStatus, string> = {
  running: "running",
  completed: "done",
  failed: "failed",
  stopped: "stopped",
  interrupted: "interrupted",
};

/** The card a `subagent` notice carries; null for any other message, or one from a server that sent none. */
export function subagentOf(m: Message): Subagent | null {
  return m.kind === "subagent" ? m.subagent ?? null : null;
}

/** How long it ran (to its end, or until now while it runs): 42s, 12m, 2h 05m. */
export function subagentRanFor(s: Subagent, now: number): string {
  return ranFor((s.ended_at ?? now) - s.started_at);
}

/** The newest card of a subagent among a conversation's messages, by the subagent's id; null when none is there. */
export function subagentIn(messages: readonly Message[], id: string): Subagent | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const s = subagentOf(messages[i]);
    if (s?.id === id) return s;
  }
  return null;
}

/** How often an open transcript is read again while its subagent runs (ms). */
export const SUBAGENT_REFRESH_MS = 3000;
