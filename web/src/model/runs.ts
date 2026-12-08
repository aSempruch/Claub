// Where the agent's messages break into runs, so replies that came at different times never read as one
// block. The Android app draws the same rule (`ConversationScreen.kt`, `runBreak`).
import type { Message } from "@protocol";

/** A gap after which the agent's next message starts a new run even within one turn (Alan, 2026-12-01: one minute). */
export const RUN_GAP_S = 60;

function agentSide(m: Message): boolean {
  return m.role === "agent" || m.kind === "activity";
}

/** Whether a divider goes above this agent-side message: it follows the agent's own message from another turn or more than a minute earlier. */
export function startsRun(m: Message, previous: Message | undefined): boolean {
  if (!previous || !agentSide(m) || !agentSide(previous)) return false;
  return m.turn_id !== previous.turn_id || m.at - previous.at > RUN_GAP_S;
}
