// Background tasks (2.12): what a conversation's agent runs on after its turn (a backgrounded command, a
// background subagent, a monitor). While any runs, the server puts the conversation in the running bucket.
import type { BackgroundSpeaker, BackgroundTask, BackgroundView, Conversation } from "@protocol";

/** Its live background tasks, oldest first; none from a server before 2.12. */
export function backgroundTasks(c: Conversation | undefined | null): BackgroundTask[] {
  return [...(c?.background_tasks ?? [])].sort((a, b) => a.started_at - b.started_at);
}

/** What a task runs in full (2.34): its whole command or prompt, or its words when the server sent none. */
export function taskFullText(t: BackgroundTask): string {
  return t.detail?.trim() || t.description;
}

/** Claude Code's task type as a word: command, agent, monitor, workflow; a Claub subagent (2.35) is a subagent, a call an agent makes a phone call;
 * any other is a task. */
export function taskKind(kind: string): string {
  switch (kind) {
    case "subagent": return "subagent";
    case "local_bash": return "command";
    case "local_agent": case "remote_agent": case "in_process_teammate": return "agent";
    case "monitor_mcp": return "monitor";
    case "local_workflow": return "workflow";
    case "phone_call": return "phone call";
    default: return "task";
  }
}

/** How often an open task's live view (2.51) is read again (ms). */
export const TASK_REFRESH_MS = 1200;

export const SPEAKER_WORDS: Record<BackgroundSpeaker, string> = { them: "Them", agent: "Assistant", event: "Call" };

/** Whether a live view (2.51) has anything to show: a monitor's, say, has nothing. */
export function hasLive(v: BackgroundView): boolean {
  return v.status !== null || v.items.length > 0 || v.output !== null || v.lines.length > 0;
}

/** Where in a call a line was said: 0:07, 12:30. */
export function lineTime(at: number): string {
  const s = Math.max(0, Math.floor(at));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** How long a task has run, coarse (it may run for hours): 42s, 12m, 2h 05m. */
export function ranFor(s: number): string {
  s = Math.max(0, Math.floor(s));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
}

/** A row's words for them: how many and the oldest's time, never a task's own words (a long command pushed the topic path off a phone's row; Alan, 2026-12-19); null for none. */
export function backgroundLine(c: Conversation, now: number): string | null {
  const tasks = backgroundTasks(c);
  if (tasks.length === 0) return null;
  const oldest = ranFor(now - tasks[0].started_at);
  return `${tasks.length} in background · ${oldest}`;
}
