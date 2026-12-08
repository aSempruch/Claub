// One dictation on `WS /app/v2/dictate`, as the Android app's `DictationSession`
// (claub-android `core/.../dictate/DictationSession.kt`): the microphone's 20 ms frames of 16 kHz
// s16le go up, Claub answers with the whole transcript so far (`partial`) and, after `{"type":"end"}`,
// all of it (`final`). Nothing is stored on Claub; the text is sent as an ordinary message.
//
// It keeps going through what a phone does to a socket: when the socket drops (a network switch, a
// server restart, its ten-minute cap, iOS suspending the page), the text heard on it is kept, audio
// waits here (`MAX_BUFFERED_FRAMES`) and a new socket is opened with backoff and given the waiting
// audio first. Only `stop()` (or `maxMs`) ends listening: then the waiting audio is sent, `end`, and
// the state becomes `over` with everything heard, once `final` comes or after `finalWaitMs` with what
// is known. `cancel()` drops it all.
//
// With `dictate_resume` (2.11) every socket names the dictation (`?dictation=<id>`): Claub keeps its
// audio and goes on recognizing it when a socket drops, so a new socket carries on and Claub's
// transcript is the whole of it. A drop after Stop reconnects and asks for the final again, for up to
// `resumableFinalWaitMs`; if it still does not come, what is known is sent with `CUT_SHORT` after it.
//
// A browser is not told why an upgrade failed (Android's 401/403/404 refusals), so every failure is
// retried; the mic button is shown only when the server has `dictate`. No DOM here: the socket, the
// microphone and the timers are handed in, so the tests stand in for them.
import { decode, type DictateFrame } from "@protocol";
import { level as rms, meter } from "../call/pcm.ts";

/** The part of WebSocket the session uses. */
export interface DictateSocket {
  binaryType: string;
  onopen: ((e: unknown) => void) | null;
  onmessage: ((e: { data: unknown }) => void) | null;
  onclose: ((e: unknown) => void) | null;
  onerror: ((e: unknown) => void) | null;
  send(data: string | ArrayBuffer): void;
  close(code?: number): void;
  readonly readyState: number;
}

/** The microphone, opened before the session starts: it delivers 640-byte frames until closed. */
export interface DictateMic {
  start(onFrame: (pcm: ArrayBuffer) => void, onGone: () => void): void;
  close(): void;
}

export type DictationState =
  /** The mic is open. `connected`: Claub is hearing it now; otherwise audio waits here. */
  | { phase: "listening"; text: string; connected: boolean }
  /** Stop was tapped: the mic is closed and Claub's last words are on their way. */
  | { phase: "finishing"; text: string }
  /** Over. `text` is what to send (blank: nothing was heard); `reason`: why it ended early, if it did. */
  | { phase: "over"; text: string; reason: string | null };

export interface SessionEnv {
  /** The `/dictate` URL (ws: or wss:), with `?dictation=<id>` when given. */
  url: (dictation: string | null) => string;
  socket?: (url: string) => DictateSocket;
  mic: DictateMic;
  /** Whether Claub resumes a named dictation (`dictate_resume`). */
  resumable: boolean;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  newId?: () => string;
  onChange?: () => void;
  backoffMs?: number[];
  finalWaitMs?: number;
  resumableFinalWaitMs?: number;
  maxMs?: number;
}

export const CANCELLED = "cancelled";
/** Reconnect waits: quick at first, then every 10 s for as long as the user keeps talking. */
export const BACKOFF_MS = [500, 1000, 2000, 5000, 10000];
export const FINAL_WAIT_MS = 20000;
/** Resuming, Claub recognizes the last of it after Stop (Whisper, retried for two minutes when it fails). */
export const RESUMABLE_FINAL_WAIT_MS = 4 * 60000;
/** After what was known when no final came in time (resuming). */
export const CUT_SHORT = "[dictation cut short: Claub did not finish transcribing it]";
/** A dictation stops (and is sent) by itself after an hour. */
export const MAX_MS = 60 * 60000;
/** Ten minutes of 20 ms frames wait here while Claub can't be reached; older audio goes first. */
export const MAX_BUFFERED_FRAMES = 30000;
/** `level` falls to this share of itself each 20 ms frame, so it reads as a meter, not a flicker. */
export const LEVEL_DECAY = 0.8;

export function join(a: string, b: string): string {
  return [a, b].filter((s) => s.trim()).join(" ").trim();
}

function randomId(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export class DictationSession {
  state: DictationState = { phase: "listening", text: "", connected: false };
  /** How loud the mic is now, 0 to 1 (a meter's scale), for the bar's waveform; 0 once listening ends.
   *  Read it on an animation frame: a frame changes it without `onChange`. */
  level = 0;

  private env: Required<SessionEnv>;
  private committed = ""; // the text of sockets (or, resuming, dictations) that are over
  private current = ""; // the latest partial on the open socket
  private id = ""; // the dictation Claub is hearing now (resuming)
  private pending: ArrayBuffer[] = []; // audio Claub has not been sent yet
  private ws: DictateSocket | null = null;
  private gen = 0;
  private open = false;
  private failures = 0;
  private stopping = false;
  private over = false;
  private timers = new Set<unknown>();

  constructor(env: SessionEnv) {
    this.env = {
      socket: (url) => new WebSocket(url) as unknown as DictateSocket,
      setTimer: (fn, ms) => setTimeout(fn, ms),
      clearTimer: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
      newId: randomId,
      onChange: () => undefined,
      backoffMs: BACKOFF_MS,
      finalWaitMs: FINAL_WAIT_MS,
      resumableFinalWaitMs: RESUMABLE_FINAL_WAIT_MS,
      maxMs: MAX_MS,
      // what is handed in as undefined keeps its default
      ...(Object.fromEntries(Object.entries(env).filter(([, v]) => v !== undefined)) as SessionEnv),
    };
  }

  get text(): string {
    return this.state.text;
  }

  start(): void {
    this.id = this.env.newId();
    this.connect();
    this.env.mic.start((pcm) => this.frame(pcm), () => this.micGone());
    this.later(this.env.maxMs, () => this.stop());
  }

  /** The user is done: what is heard is finished off and the state becomes `over`. */
  stop(): void {
    if (this.over || this.stopping) return;
    this.stopping = true;
    this.env.mic.close();
    this.level = 0;
    if (this.open) this.sendEnd();
    else if (!this.pending.length) return this.finish(null);
    else if (!this.ws) this.connect(); // skip the backoff: the user is waiting
    this.later(this.env.resumable ? this.env.resumableFinalWaitMs : this.env.finalWaitMs, () => this.finalTimeout());
    this.publish();
  }

  /** Drops the dictation: nothing more is sent, and the state is `over` with no text. */
  cancel(): void {
    if (this.over) return;
    this.committed = "";
    this.current = "";
    this.drop();
    this.finish(CANCELLED);
  }

  /** A socket that was waiting out its backoff is tried now (the page came back, the network did). */
  retryNow(): void {
    if (this.over || this.ws) return;
    this.connect();
  }

  private frame(pcm: ArrayBuffer): void {
    if (this.over || this.stopping) return;
    this.level = Math.max(meter(rms(pcm)), this.level * LEVEL_DECAY);
    if (this.open && !this.pending.length && this.ws?.readyState === 1) {
      this.ws.send(pcm);
    } else {
      this.pending.push(pcm);
      if (this.pending.length > MAX_BUFFERED_FRAMES) this.pending.shift();
    }
  }

  private micGone(): void {
    // The mic failed or was taken away: finish with what was heard.
    if (!this.stopping && !this.over) this.stop();
  }

  private connect(): void {
    const g = ++this.gen;
    this.open = false;
    const ws = this.env.socket(this.env.url(this.env.resumable ? this.id : null));
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onopen = () => {
      if (g === this.gen) this.opened();
    };
    ws.onmessage = (e) => {
      if (g !== this.gen || typeof e.data !== "string") return;
      let frame;
      try {
        frame = decode("DictateFrame", JSON.parse(e.data));
      } catch {
        return; // a frame this client does not know
      }
      this.onFrame(frame);
    };
    ws.onclose = () => {
      if (g === this.gen) this.gone();
    };
    ws.onerror = () => undefined; // onclose follows
    this.publish();
  }

  private opened(): void {
    this.open = true;
    this.failures = 0;
    while (this.pending.length && this.ws?.readyState === 1) this.ws.send(this.pending.shift()!);
    if (this.stopping) this.sendEnd();
    this.publish();
  }

  private gone(): void {
    // Resuming, Claub still has what this socket heard: its next partial or final covers it.
    this.drop(!this.env.resumable);
    // Resuming, the final is still Claub's to give: ask again on a new socket.
    if (this.stopping && !this.pending.length && !this.env.resumable) return this.finish(null);
    this.retry();
  }

  private onFrame(frame: DictateFrame): void {
    switch (frame.type) {
      case "partial":
        this.current = frame.text.trim();
        break;
      case "final":
        this.current = frame.text.trim();
        this.drop();
        this.id = this.env.newId(); // that dictation is over on Claub; what follows is a new one
        if (this.stopping && !this.pending.length) return this.finish(null);
        this.connect(); // audio that waited while Claub was finishing still goes, or Claub's own cap: carry on
        break;
      case "ended":
        this.drop();
        this.id = this.env.newId();
        if (frame.reason === "no_speech") {
          if (this.stopping && !this.pending.length) return this.finish(null);
          if (!this.stopping) this.connect();
        } else {
          // Claub could not hear it (its speech recognition is down): keep the audio and try again.
          this.failures++;
          if (this.stopping && !this.pending.length) return this.finish(null);
          this.retry();
        }
        break;
      default:
        return;
    }
    this.publish();
  }

  private finalTimeout(): void {
    if (this.over) return;
    this.drop();
    if (this.env.resumable && this.committed.trim()) this.committed = join(this.committed, CUT_SHORT);
    this.finish(null);
  }

  private sendEnd(): void {
    if (this.ws?.readyState === 1) this.ws.send(JSON.stringify({ type: "end" }));
  }

  /** Forgets the socket (closing it), keeping what was heard on it (`commit`: as over; otherwise as the
   *  resumed dictation's text so far, which Claub's next partial replaces). */
  private drop(commit = true): void {
    this.gen++;
    const ws = this.ws;
    this.ws = null;
    this.open = false;
    if (ws) {
      ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
      try {
        ws.close(1000);
      } catch {
        // already closed
      }
    }
    if (commit) {
      this.committed = join(this.committed, this.current);
      this.current = "";
    }
  }

  private retry(): void {
    const b = this.env.backoffMs;
    const wait = b[Math.min(this.failures, b.length - 1)];
    this.failures++;
    const g = this.gen;
    this.later(wait, () => {
      if (g === this.gen && !this.ws && !this.over) this.connect();
    });
    this.publish();
  }

  private finish(reason: string | null): void {
    if (this.over) return;
    this.over = true;
    this.env.mic.close();
    this.level = 0;
    for (const t of this.timers) this.env.clearTimer(t);
    this.timers.clear();
    this.drop();
    this.pending = [];
    this.state = { phase: "over", text: join(this.committed, this.current), reason };
    this.env.onChange();
  }

  private publish(): void {
    if (this.over) return;
    const text = join(this.committed, this.current);
    this.state = this.stopping ? { phase: "finishing", text } : { phase: "listening", text, connected: this.open };
    this.env.onChange();
  }

  private later(ms: number, fn: () => void): unknown {
    const h = this.env.setTimer(() => {
      this.timers.delete(h);
      fn();
    }, ms);
    this.timers.add(h);
    return h;
  }
}
