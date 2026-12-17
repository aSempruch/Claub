// Calls in this tab, as the Android app's `CallManager` without Telecom. One call at a time.
//
// - `start` calls the agent in a conversation, or in a new voice conversation of a topic: the
//   microphone first (the only time the browser asks for it), then `POST /calls`, then the audio
//   socket. `409 call_in_progress` is `CallBusy`; Claub's other refusals are said in words.
// - Claub's own view of the call (`call` frames on `/events`, `/sync`'s call, `GET /calls/current`
//   after each catch-up) rings an incoming call while the tab is open, and stops one that was
//   answered, declined or ended elsewhere. A call this tab holds the socket of is left to it (its
//   session reopens a dropped socket itself), unless Claub ends it while the socket is reopening.
// - `answer` opens the microphone and the socket; `decline` sends only the decline (Claub snoozes a
//   reminder's call itself). `hangup` ends a running call, declines a ringing one.
// - A ring gives up after `ring_s` and a grace; an ended call stays on screen a moment, with why.
//
// The browser registers no device for calls: `POST /calls` goes without `device_id` (the tab
// carries the audio itself, and a Web Push registration has no `calls`, which Claub would refuse).
import type { Call } from "@protocol";
import { ApiError, NetworkError } from "../data/api.ts";
import { MicError } from "./audio.ts";
import { CallSession, type CallAudio, type CallSocket } from "./session.ts";

export type CallPhase = "ringing" | "connecting" | "connected" | "reconnecting" | "ended";

/** The call on screen. */
export interface CallView {
  callId: string;
  conversationId: string;
  topicId: string;
  /** The topic's title (Claub's `title`). */
  title: string;
  outgoing: boolean;
  phase: CallPhase;
  /** Why it ended: Claub's reason, or `answered_elsewhere`, `gone`, `cancelled`. */
  reason: string | null;
  muted: boolean;
  /** When Claub said `connected` (this clock, ms), for the timer. */
  connectedAt: number | null;
}

/** A call is already ringing or running: here, or (Claub's `409 call_in_progress`) elsewhere. */
export class CallBusy extends Error {
  constructor(readonly running: Call | null = null) {
    super("Another call is in progress.");
  }
}

export interface CallApi {
  start(body: { conversation_id?: string; topic_id?: string; voice_model?: string; voice_effort?: string }): Promise<Call>;
  decline(callId: string): Promise<void>;
  current(): Promise<Call | null>;
}

export interface CallEnv {
  api: CallApi;
  audio: () => CallAudio;
  /** The audio socket's URL (ws: or wss:). */
  audioUrl: (callId: string) => string;
  socket?: (url: string) => CallSocket;
  now?: () => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

const RING_GRACE_MS = 10000;
const ENDED_SHOWN_MS = 4000;
const ENDED_KEPT = 50;

/** What to tell Alan when a call could not start. */
export function refusal(e: unknown): string {
  if (e instanceof CallBusy) return e.running?.title ? `Another call is in progress, in ${e.running.title}.` : e.message;
  if (e instanceof MicError) return e.message;
  if (e instanceof NetworkError) return "Offline. A call needs a connection.";
  if (e instanceof ApiError) {
    switch (e.code) {
      case "call_in_progress": return "Another call is in progress.";
      case "topic_closed": return "The topic is closed. Reopen it to call.";
      case "no_calls": return "This browser isn't set up for calls.";
      case "unavailable": return "Calls aren't available right now.";
      default: return e.message;
    }
  }
  return e instanceof Error ? e.message : String(e);
}

/** How the bar says a call ended. */
export function endedText(reason: string | null): string {
  switch (reason) {
    case "unanswered": case "gone": return "No answer";
    case "declined": return "Declined";
    case "answered_elsewhere": return "Answered on another device";
    case "cancelled": return "Call ended elsewhere";
    case "error": return "Call failed";
    case "lost": return "Connection lost";
    case "no_mic": return "No microphone";
    default: return "Call ended";
  }
}

export class CallManager {
  view: CallView | null = null;
  session: CallSession | null = null;
  /** `start` is waiting for the microphone or `POST /calls`. */
  dialing = false;
  private answered = false;
  private ended: string[] = [];
  private ringTimer: unknown = null;
  private clearTimerHandle: unknown = null;
  private listeners = new Set<() => void>();
  private env: Required<CallEnv>;

  constructor(env: CallEnv) {
    this.env = {
      socket: (url) => new WebSocket(url) as unknown as CallSocket,
      now: () => Date.now(),
      setTimer: (fn, ms) => setTimeout(fn, ms),
      clearTimer: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
      ...env,
    } as Required<CallEnv>;
  }

  subscribe(fn: () => void): () => void {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  private changed(): void {
    for (const l of [...this.listeners]) l();
  }

  /** A call is ringing, starting or running here (an ended one still on screen does not count). */
  get busy(): boolean {
    return this.dialing || (!!this.view && this.view.phase !== "ended");
  }

  /** The agent is speaking (its audio is loud), for the bar's indicator. */
  get speaking(): boolean {
    return this.session?.speaking ?? false;
  }

  // ------------------------------------------------------------ calling out

  /**
   * Calls the agent in a conversation, or in a new voice conversation of a topic; with `voiceModel` (2.36) and
   * `voiceEffort` (2.38) the call runs on that model and effort, which stay the conversation's voice model and effort.
   * Throws `CallBusy`, a `MicError` or Claub's refusal.
   */
  async start(target: { conversationId: string } | { topicId: string }, voiceModel?: string, voiceEffort?: string): Promise<CallView> {
    if (this.busy) throw new CallBusy();
    this.dialing = true;
    this.changed();
    const audio = this.env.audio();
    let call: Call;
    try {
      await audio.open();
      call = await this.env.api.start({
        ...("conversationId" in target ? { conversation_id: target.conversationId } : { topic_id: target.topicId }),
        ...(voiceModel ? { voice_model: voiceModel } : {}),
        ...(voiceEffort ? { voice_effort: voiceEffort } : {}),
      });
    } catch (e) {
      audio.close();
      this.dialing = false;
      this.changed();
      if (e instanceof ApiError && e.code === "call_in_progress") throw new CallBusy((e.details?.call as Call | undefined) ?? null);
      throw e;
    }
    this.dialing = false;
    if (this.busy) {
      // An incoming call got here first: give up this one.
      audio.close();
      void this.env.api.decline(call.id).catch(() => undefined);
      this.changed();
      throw new CallBusy();
    }
    this.show({ callId: call.id, conversationId: call.conversation_id, topicId: call.topic_id, title: call.title, outgoing: true, phase: "connecting", reason: null, muted: false, connectedAt: null });
    this.answered = true;
    this.openSession(call.id, audio);
    return this.view!;
  }

  // ------------------------------------------------------------ Claub's view

  /** A `call` frame, `/sync`'s call or `GET /calls/current` (null: no call is ringing or up). */
  serverCall(c: Call | null): void {
    const v = this.view;
    if (c === null) {
      if (v && v.phase === "ringing" && !this.answered) this.end("gone");
      return;
    }
    if (!v || v.phase === "ended" || v.callId !== c.id) {
      if (c.state === "ringing" && c.direction === "incoming" && !this.busy && !this.ended.includes(c.id)) this.ring(c);
      return;
    }
    if (this.answered) {
      // Our socket reports its own end, unless it is reopening and Claub gave up on it first.
      if (c.state === "ended" && this.session?.phase === "reconnecting") this.end(c.reason ?? "lost");
      return;
    }
    if (c.state === "connected") this.end("answered_elsewhere");
    else if (c.state === "ended") this.end(c.reason === "hangup" ? "cancelled" : c.reason ?? "hangup");
  }

  private ring(c: Call): void {
    this.answered = false;
    this.show({ callId: c.id, conversationId: c.conversation_id, topicId: c.topic_id, title: c.title, outgoing: false, phase: "ringing", reason: null, muted: false, connectedAt: null });
    // `ring_s` from when Claub started it (its clock may differ a little; the grace covers that).
    this.ringTimer = this.env.setTimer(() => {
      if (this.view?.callId === c.id && this.view.phase === "ringing") this.end("unanswered");
    }, c.ring_s * 1000 + RING_GRACE_MS);
  }

  // ------------------------------------------------------------ answering, ending

  /** Answers the ringing call: the microphone, then the audio socket. */
  async answer(): Promise<void> {
    const v = this.view;
    if (!v || v.phase !== "ringing" || this.answered) return;
    this.answered = true;
    this.env.clearTimer(this.ringTimer);
    this.update({ phase: "connecting" });
    const audio = this.env.audio();
    try {
      await audio.open();
    } catch (e) {
      audio.close();
      if (this.view?.callId === v.callId && this.view.phase === "connecting") {
        // Without a microphone the call cannot be answered here; it keeps ringing on the phone.
        this.answered = false;
        this.end("no_mic");
      }
      throw e;
    }
    if (this.view?.callId !== v.callId || this.view.phase === "ended") {
      audio.close();
      return;
    }
    this.openSession(v.callId, audio);
  }

  /** Declines the ringing call. */
  decline(): void {
    const v = this.view;
    if (!v || v.phase !== "ringing" || this.answered) return;
    this.end("declined");
    void this.env.api.decline(v.callId).catch(() => undefined);
  }

  /** Ends a running call; declines a ringing one. */
  hangup(): void {
    const v = this.view;
    if (!v || v.phase === "ended") return;
    if (v.phase === "ringing" && !this.answered) return this.decline();
    if (this.session) {
      // Hung up before the socket opened: Claub would hold the slot until `ring_s`, so free it.
      if (v.outgoing && !this.session.opened) void this.env.api.decline(v.callId).catch(() => undefined);
      return this.session.hangup();
    }
    this.end("hangup");
  }

  toggleMute(): void {
    if (!this.session || this.view?.phase === "ended") return;
    this.session.setMuted(!this.session.muted);
  }

  /** The page is going away: a running call is hung up; a ringing one is left to ring on the phone. */
  pageHide(): void {
    if (this.session) this.session.close();
    else if (this.view && this.view.phase !== "ended") this.end("cancelled");
  }

  // ------------------------------------------------------------ the session

  private openSession(callId: string, audio: CallAudio): void {
    const session = new CallSession(callId, this.env.audioUrl(callId), audio, {
      socket: this.env.socket, now: this.env.now, setTimer: this.env.setTimer, clearTimer: this.env.clearTimer,
      onChange: () => {
        if (this.session !== session || !this.view || this.view.phase === "ended") return;
        this.update({
          phase: session.phase === "connected" || session.phase === "reconnecting" ? session.phase : this.view.phase,
          connectedAt: session.connectedAt, muted: session.muted,
        });
      },
      onEnded: (reason) => {
        if (this.session !== session) return;
        if (reason === "refused") void this.whyRefused(callId);
        else this.end(reason);
      },
    });
    this.session = session;
    session.start();
  }

  /** The upgrade was refused: answered on another device (409), or over (404). Claub says which. */
  private async whyRefused(callId: string): Promise<void> {
    let now: Call | null = null;
    try {
      now = await this.env.api.current();
    } catch {
      // unknown: say it failed
    }
    if (this.view?.callId !== callId) return;
    this.end(now?.id === callId && now.state === "connected" ? "answered_elsewhere" : now?.id === callId ? "error" : "gone");
  }

  private show(v: CallView): void {
    this.env.clearTimer(this.clearTimerHandle);
    this.env.clearTimer(this.ringTimer);
    this.session = null;
    this.view = v;
    this.changed();
  }

  private update(p: Partial<CallView>): void {
    if (!this.view) return;
    this.view = { ...this.view, ...p };
    this.changed();
  }

  private end(reason: string): void {
    const v = this.view;
    if (!v || v.phase === "ended") return;
    this.env.clearTimer(this.ringTimer);
    this.ended = [...this.ended, v.callId].slice(-ENDED_KEPT);
    const session = this.session;
    this.session = null;
    this.answered = false;
    session?.close();
    this.view = { ...v, phase: "ended", reason };
    this.changed();
    this.clearTimerHandle = this.env.setTimer(() => {
      if (this.view?.callId === v.callId && this.view.phase === "ended") {
        this.view = null;
        this.changed();
      }
    }, ENDED_SHOWN_MS);
  }
}
