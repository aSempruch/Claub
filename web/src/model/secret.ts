// A secret request (2.18): an agent asks Alan for a password or token, which goes straight to the tool
// that needs it. These are the card's rules; the value itself never passes through here.
import type { Message, SecretRequest, SecretState } from "@protocol";
import { ApiError, NetworkError } from "../data/api.ts";
import { SealError } from "./sealing.ts";

/** What a closed request's line says after the label. */
export const SECRET_WORDS: Record<SecretState, string> = {
  pending: "Waiting",
  provided: "Entered",
  skipped: "Skipped",
  expired: "Expired",
  cancelled: "Cancelled",
};

/** The longest value the server takes (characters). */
export const SECRET_MAX = 4096;

/**
 * The request a `secret` notice shows, as it is at *now* (server seconds): a pending one whose time is up
 * is expired, though the server has not said so yet. *answered* is the state an answer (or a 409) gave
 * before the message itself changed. Null when the message carries no request.
 */
export function secretOf(m: Message, now: number, answered?: SecretState | null): SecretRequest | null {
  const s = m.secret;
  if (!s) return null;
  if (s.state !== "pending") return s;
  if (answered && answered !== "pending") return { ...s, state: answered };
  if (now >= s.expires_at) return { ...s, state: "expired" };
  return s;
}

/** "expires in 9 min", "expires in 40 s"; seconds left on the server's clock. */
export function expiresIn(left: number): string {
  if (left <= 0) return "expired";
  if (left < 60) return `expires in ${Math.ceil(left)} s`;
  return `expires in ${Math.max(1, Math.round(left / 60))} min`;
}

/** Why the value cannot be sent as it is, or null. */
export function valueProblem(value: string): string | null {
  if (value.length === 0) return "Type it first, or Skip.";
  if (value.length > SECRET_MAX) return `Too long: at most ${SECRET_MAX} characters.`;
  return null;
}

/** What an answer that failed means for the card: the state it is now in (a 409, a 404) and a short line. */
export function answerFailure(e: unknown): { closed: SecretState | null; text: string } {
  if (e instanceof ApiError) {
    if (e.status === 409 && e.code === "secret_closed") {
      const raw = e.details?.state;
      const state: SecretState = raw === "provided" || raw === "skipped" || raw === "expired" || raw === "cancelled" ? raw : "expired";
      return { closed: state, text: `No longer waiting: ${SECRET_WORDS[state].toLowerCase()}.` };
    }
    if (e.status === 404) return { closed: "cancelled", text: "The request is gone." };
    if (e.status === 400) return { closed: null, text: e.message };
    return { closed: null, text: e.transient ? "Not sent. Try again." : e.message };
  }
  if (e instanceof SealError) return { closed: null, text: e.message };
  if (e instanceof NetworkError) return { closed: null, text: "Offline. Not sent; try again." };
  return { closed: null, text: "Not sent. Try again." };
}

/**
 * The requests in a conversation still waiting at *now*, oldest first: the ones the dock above the message
 * box shows. *answered* gives the state an answer here left a request in before its message changed.
 */
export function pendingSecrets(
  messages: readonly Message[],
  now: number,
  answered: (id: string) => SecretState | null | undefined = () => null,
): Message[] {
  return messages
    .filter((m) => m.kind === "secret" && m.secret && secretOf(m, now, answered(m.secret.id))?.state === "pending")
    .sort((a, b) => a.order - b.order);
}
