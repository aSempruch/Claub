// When this device tells the server what it shows and whether Alan is using it.
//
// The server counts "active" for 30 s after a frame that says so and holds a reply's notification
// meanwhile, so a frame follows a touch at once (then at most every 10 s while he keeps touching),
// every change (the conversation, the window hidden or shown, focus lost), and one a minute.

/** While Alan keeps touching, how often the server is told he is active (it forgets after 30 s). */
export const ACTIVE_RESEND_MS = 10000;

export interface PresenceEnv {
  now(): number;
  visible(): boolean;
  focused(): boolean;
  send(frame: { conversation_id: string | null; visible: boolean; active: boolean }): void;
}

export function presenceTracker(conversationId: string | null, env: PresenceEnv) {
  let touched = true; // arriving at a conversation is a touch
  let saidActiveAt: number | null = null;
  const send = () => {
    const active = touched && env.focused() && env.visible();
    env.send({ conversation_id: conversationId, visible: env.visible(), active });
    saidActiveAt = active ? env.now() : null;
    touched = false;
  };
  return {
    /** Now, and on every change of what is on screen or of focus, and once a minute. */
    send,
    /** A key, a click, the window focused. */
    touch() {
      touched = true;
      if (saidActiveAt === null || env.now() - saidActiveAt >= ACTIVE_RESEND_MS) send();
    },
  };
}
