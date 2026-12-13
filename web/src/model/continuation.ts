// A deploy queued (2.29): the conversation's agent set a continuation (`continue_here`) before starting a
// restart of Claub, and waits for it. Alan wants to see at a glance that a conversation finished its change
// and queued the deploy, without reading the reply (2026-12-13); its wake divider then shows it came back.
import type { Conversation } from "@protocol";
import { due } from "./fmt.ts";

/** The tooltip of its "deploy queued" chip, or null when it waits for no restart (or the server is before 2.29). */
export function deployQueued(c: Conversation | undefined | null, now: number, skew = 0): string | null {
  const k = c?.continuation;
  if (!k) return null;
  return `Deploy queued: the agent set a continuation at ${due(k.set_at, now, skew)} and waits for Claub to restart. `
    + `It wakes when Claub is back, or at ${due(k.due_at, now, skew)} if no restart came by then.`;
}
