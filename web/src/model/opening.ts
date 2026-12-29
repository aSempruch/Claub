// Where a conversation that was just opened starts: at its end, or at the start of the reply that waited unread.
import type { Conversation, Message } from "@protocol";

/** The conversation coming on screen: when (server time), and the newest message read by then. */
export interface Opening { convId: string; at: number; readThrough: string | null }

/**
 * The reply to start at (Alan, 2026-12-29): the last one, when it was finished before the conversation was opened and
 * not read yet. Null, so the view opens at its end: a turn is running, everything was read, Alan wrote after it, or
 * the held messages are older than the conversation says. A reply that comes while the conversation is on screen is
 * later than the opening and never moves the view. The Android app has the same rule (`replyToStartAt`).
 */
export function replyToStartAt(messages: Message[], conv: Conversation, opening: Opening): string | null {
  if (conv.run === "running" || conv.last_message?.id !== messages.at(-1)?.id) return null;
  const last = messages.findLast((m) => m.role === "user" || (m.role === "agent" && m.kind === "text"));
  if (!last || last.role === "user" || last.at > opening.at) return null;
  const read = messages.find((m) => m.id === opening.readThrough);
  return !read || read.order < last.order ? last.id : null;
}
