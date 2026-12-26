// A pending continuation (2.29): the agent paused its work here and carries on by itself, at a time or once Claub has
// restarted (2.47 `after_restart`: a deploy it started, `due_at` being only the fallback if none comes).
import type { Conversation } from "@protocol";
import { due } from "./fmt.ts";

/** What its chip says the conversation waits for, and the tooltip; null when none is pending (or the server is before 2.29). */
export function wakeDue(c: Conversation | undefined | null, now: number, skew = 0): { label: string; title: string; restart: boolean } | null {
  const k = c?.continuation;
  if (!k) return null;
  const at = due(k.due_at, now, skew);
  const set = `Set at ${due(k.set_at, now, skew)}: the agent carries on here`;
  return k.after_restart
    ? { label: "waiting for restart", title: `${set} once Claub has restarted, or at ${at} if it has not by then.`, restart: true }
    : { label: `wakes at ${at}`, title: `${set} at ${at}.`, restart: false };
}
