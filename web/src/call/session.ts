// One call's audio socket, `WS /app/v2/calls/{id}/audio`, as the Android app's `CallSession`:
//
// - Opening the socket answers the call (or, for a call made here, joins it). The microphone was
//   opened before (`CallAudio.open`, the only place the browser asks for it).
// - Frames go up only after Claub's `connected` (it drops earlier ones) and never while muted: a
//   muted call sends nothing. Binary frames from Claub are played. `micLevel` is how loud the
//   frames going up are, 0 once none has gone up for a moment (muted, not connected, closed).
// - `ended` ends the session once, with Claub's reason. `hangup()` sends `{"type":"hangup"}` and
//   waits for Claub's `ended` and close, or gives up after 3 s.
// - A socket that opened and then closes without either (a network blip) is reopened: the call
//   is `reconnecting`, nothing goes up, and the socket is tried again with backoff for 20 s; Claub
//   keeps the call that long and says `connected` again on the new socket. After that it ends `lost`.
// - A browser is not told why an upgrade was refused (404 over, 409 answered elsewhere): a socket
//   that closes before it opened ends as `refused`, and the manager asks Claub what happened.
import { decode } from "@protocol";
import { level } from "./pcm.ts";

/** The part of WebSocket the session uses, so tests can stand in for it. */
export interface CallSocket {
  binaryType: string;
  onopen: ((e: unknown) => void) | null;
  onmessage: ((e: { data: unknown }) => void) | null;
  onclose: ((e: unknown) => void) | null;
  onerror: ((e: unknown) => void) | null;
  send(data: string | ArrayBuffer): void;
  close(code?: number): void;
  readyState: number;
}

/** The microphone and the loudspeaker of one call. */
export interface CallAudio {
  /** Asks for the microphone and gets the audio ready. Throws a `MicError`. */
  open(): Promise<void>;
  /** Starts delivering 640-byte frames of the microphone. */
  start(onFrame: (pcm: ArrayBuffer) => void): void;
  /** Plays one frame (any length of s16le at 16 kHz) from Claub. */
  play(pcm: ArrayBuffer): void;
  setMuted(muted: boolean): void;
  /** Whether the browser says it cancels echo on this microphone; null when it does not say. */
  readonly echoCancelled: boolean | null;
  /** The microphone's name (no "Default - "); null before it is open. */
  readonly micName: string | null;
  close(): void;
}

export type SessionPhase = "connecting" | "connected" | "reconnecting" | "ended";

/** Why a session ended: Claub's reason (`hangup`, `declined`, `unanswered`, `error`, `lost`), or `refused` (the upgrade failed). */
export type SessionEnd = string;

export interface SessionHooks {
  socket?: (url: string) => CallSocket;
  now?: () => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  onChange?: () => void;
  /** Once. `local`: this side hung up. */
  onEnded?: (reason: SessionEnd, local: boolean) => void;
}

const HANGUP_TIMEOUT_MS = 3000;
/** How long a lost socket is tried again (Claub keeps the call as long), and the waits between tries. */
export const RECONNECT_WINDOW_MS = 20000;
const RECONNECT_BACKOFF_MS = [0, 500, 1000, 2000, 4000];
/** How loud a frame from Claub must be to count as the agent speaking, and for how long after. */
const SPEAKING_LEVEL = 0.015;
const SPEAKING_HOLD_MS = 350;
/** How long the last frame sent stands for the microphone's level. */
const SENT_HOLD_MS = 120;

export class CallSession {
  phase: SessionPhase = "connecting";
  muted = false;
  /** When Claub said `connected` (this clock, ms). */
  connectedAt: number | null = null;
  framesSent = 0;
  framesReceived = 0;
  private lastLoud = -Infinity;
  private lastSent = -Infinity;
  private sentLevel = 0;
  private ws: CallSocket | null = null;
  private open = false;
  private finished = false;
  private local = false;
  private endReason: string | null = null;
  private hangupTimer: unknown = null;
  private reconnectTimer: unknown = null;
  private lostAt = 0;
  private tries = 0;
  private micStarted = false;
  private h: Required<SessionHooks>;

  constructor(readonly callId: string, readonly url: string, readonly audio: CallAudio, hooks: SessionHooks = {}) {
    this.h = {
      socket: hooks.socket ?? ((u) => new WebSocket(u) as unknown as CallSocket),
      now: hooks.now ?? (() => Date.now()),
      setTimer: hooks.setTimer ?? ((fn, ms) => setTimeout(fn, ms)),
      clearTimer: hooks.clearTimer ?? ((t) => clearTimeout(t as ReturnType<typeof setTimeout>)),
      onChange: hooks.onChange ?? (() => undefined),
      onEnded: hooks.onEnded ?? (() => undefined),
    };
  }

  /** The socket opened (Claub has the call's audio here). */
  get opened(): boolean {
    return this.open;
  }

  /** RMS (0..1) of the last frame sent up; 0 when nothing has been sent for a moment. */
  get micLevel(): number {
    return this.h.now() - this.lastSent < SENT_HOLD_MS ? this.sentLevel : 0;
  }

  /** The agent's audio was loud a moment ago. */
  get speaking(): boolean {
    return this.phase === "connected" && this.h.now() - this.lastLoud < SPEAKING_HOLD_MS;
  }

  start(): void {
    const ws = this.h.socket(this.url);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onopen = () => {
      if (this.finished || ws !== this.ws) return;
      this.open = true;
      this.tries = 0;
      if (this.micStarted) return;
      this.micStarted = true;
      this.audio.start((pcm) => {
        if (this.phase !== "connected" || this.muted || this.ws?.readyState !== 1) return;
        this.sentLevel = level(pcm); // before send: the buffer may be transferred
        this.ws.send(pcm);
        this.lastSent = this.h.now();
        this.framesSent++;
      });
    };
    ws.onmessage = (e) => {
      if (this.finished || ws !== this.ws) return;
      if (typeof e.data === "string") return this.text(e.data);
      const pcm = e.data instanceof ArrayBuffer ? e.data : ArrayBuffer.isView(e.data) ? (e.data.buffer as ArrayBuffer) : null;
      if (!pcm) return;
      this.framesReceived++;
      if (level(pcm) > SPEAKING_LEVEL) this.lastLoud = this.h.now();
      this.audio.play(pcm);
    };
    ws.onclose = () => {
      if (ws !== this.ws) return; // replaced
      if (this.endReason || this.local) return this.finish(this.endReason ?? "hangup");
      if (this.phase === "reconnecting") return this.retry();
      if (!this.open) return this.finish("refused");
      this.phase = "reconnecting";
      this.lostAt = this.h.now();
      this.tries = 0;
      this.h.onChange();
      this.retry();
    };
    ws.onerror = () => undefined;
  }

  /** Opens the socket again after the next backoff step, or ends the call `lost` once the window is over. */
  private retry(): void {
    if (this.finished) return;
    const wait = RECONNECT_BACKOFF_MS[Math.min(this.tries, RECONNECT_BACKOFF_MS.length - 1)];
    if (this.h.now() + wait - this.lostAt >= RECONNECT_WINDOW_MS) return this.finish("lost");
    this.tries++;
    this.reconnectTimer = this.h.setTimer(() => {
      if (!this.finished) this.start();
    }, wait);
  }

  private text(data: string): void {
    let frame;
    try {
      frame = decode("CallAudioFrame", JSON.parse(data));
    } catch {
      return;
    }
    if (frame.type === "connected" && this.phase !== "connected") {
      this.phase = "connected";
      this.connectedAt ??= this.h.now();
      this.h.onChange();
    } else if (frame.type === "ended") {
      this.endReason = frame.reason;
      this.finish(frame.reason);
    }
  }

  setMuted(muted: boolean): void {
    if (this.muted === muted) return;
    this.muted = muted;
    this.audio.setMuted(muted);
    this.h.onChange();
  }

  /** Ends the call from this side: `{"type":"hangup"}`, then Claub's `ended` and close (or a timeout). */
  hangup(): void {
    if (this.finished) return;
    this.local = true;
    const ws = this.ws;
    if (!this.open || !ws || ws.readyState !== 1) {
      // Not open yet: closing it is the hangup.
      ws?.close();
      return this.finish("hangup");
    }
    try {
      ws.send(JSON.stringify({ type: "hangup" }));
    } catch {
      return this.finish("hangup");
    }
    this.hangupTimer = this.h.setTimer(() => this.finish("hangup"), HANGUP_TIMEOUT_MS);
  }

  /** Tears the session down at once (the page is going away); Claub sees the hangup, then the close. */
  close(): void {
    if (this.finished) return;
    this.local = true;
    try {
      if (this.ws?.readyState === 1) this.ws.send(JSON.stringify({ type: "hangup" }));
    } catch {
      // closing anyway
    }
    this.finish(this.endReason ?? "hangup");
  }

  private finish(reason: string): void {
    if (this.finished) return;
    this.finished = true;
    this.h.clearTimer(this.hangupTimer);
    this.h.clearTimer(this.reconnectTimer);
    const ws = this.ws;
    if (ws && ws.readyState <= 1) {
      try {
        ws.close(1000);
      } catch {
        // already gone
      }
    }
    this.audio.close();
    this.phase = "ended";
    this.h.onChange();
    this.h.onEnded(reason, this.local);
  }
}
