// A pending continuation (2.29): the agent asked for one more turn here (`continue_here`), at a time or as soon as
// Claub restarts, whichever comes first. An agent sets one before a deploy, and also as a plain timer to try
// something again, so the chip says only what is sure: when it wakes at the latest (Alan, 2026-12-25: "deploy
// queued" on a conversation that was retrying the browser misled him).
import type { Conversation } from "@protocol";
import { due } from "./fmt.ts";

/** The words of its chip and the tooltip, or null when none is pending (or the server is before 2.29). */
export function wakeDue(c: Conversation | undefined | null, now: number, skew = 0): { label: string; title: string } | null {
  const k = c?.continuation;
  if (!k) return null;
  const at = due(k.due_at, now, skew);
  return {
    label: `wakes by ${at}`,
    title: `At ${due(k.set_at, now, skew)} the agent set itself to continue here at ${at}, or sooner if Claub restarts.`,
  };
}
