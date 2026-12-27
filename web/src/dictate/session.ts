// One dictation on `WS /app/v2/dictate`, as the Android app's `DictationSession`
// (claub-android `core/.../dictate/DictationSession.kt`): the microphone's 20 ms frames of 16 kHz
// s16le go up, Claub answers with the whole transcript so far (`partial`) and, after `{"type":"end"}`,
// all of it (`final`). Nothing is stored on Claub; the text is sent as an ordinary message.
//
// Nothing said is lost to the connection, however bad (Alan, 2026-12-27: later is fine, holes are not).
// A frame handed to a socket is not a frame delivered: what a dying socket had queued never arrives. So
// everything said stays here until Claub's `final` for it, Claub counts the frames it has taken
// (`received`, 2.49), and every socket names the dictation (`?dictation=<id>`), which Claub keeps when a
// socket drops (a network switch, a server restart, iOS suspending the page): a new socket goes on from
// Claub's count, from the start when Claub no longer has it. On a good connection frames stream as they
// are said. At most `WINDOW_FRAMES` are on their way at once, and when Claub's count stands still for
// `stallMs` the socket is given up for a new one (longer each time in a row, for a link that is only slow).
//
// Only `stop()` (or `maxMs`, or `MAX_KEPT_FRAMES` waiting here) ends listening: then what is left is
// sent, `end`, and the state becomes `over` with everything heard once `final` comes. That takes as long
// as the connection needs; only after `giveUpMs` without any progress, or `MAX_ERRORS` failures of
// Claub's own, is it over as `INCOMPLETE`. `cancel()` drops it all.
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
  /** Over. Without a `reason`, `text` is all of it, to send (blank: nothing was heard). With one it ended
   *  before all of it was heard, and `text` is only what is known: never sent as if it were whole. */
  | { phase: "over"; text: string; reason: string | null };

export interface SessionEnv {
  /** The `/dictate` URL (ws: or wss:), with `?dictation=<id>`. */
  url: (dictation: string) => string;
  socket?: (url: string) => DictateSocket;
  mic: DictateMic;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  /** A clock, in ms. */
  now?: () => number;
  newId?: () => string;
  onChange?: () => void;
  backoffMs?: number[];
  stallMs?: number;
  giveUpMs?: number;
  maxMs?: number;
}

export const CANCELLED = "cancelled";
/** Reconnect waits: quick at first, then every 10 s for as long as the user keeps talking. */
export const BACKOFF_MS = [500, 1000, 2000, 5000, 10000];
/** Not all of it could be heard: the connection stayed away, or Claub kept failing. */
export const INCOMPLETE = "incomplete";
/** A socket on which nothing more is received for this long is given up for a new one (twice, then four times as long in a row). */
export const STALL_MS = 10000;
/** With everything received, the socket is renewed this often until the final comes, in case it died. */
export const FINAL_CHECK_MS = 45000;
/** After Stop, this long without anything getting through ends it as `INCOMPLETE`. */
export const GIVE_UP_MS = 30 * 60000;
/** Times in a row Claub may fail to hear it before it ends as `INCOMPLETE`. */
export const MAX_ERRORS = 3;
/** Ten seconds of audio (320 kB) on their way at most. */
export const WINDOW_FRAMES = 500;
const CHECK_MS = 1000;
/** A dictation stops (and is sent) by itself after an hour. */
export const MAX_MS = 60 * 60000;
/** Half an hour of 20 ms frames (58 MB) may wait here; then listening stops, rather than any of it being lost. */
export const MAX_KEPT_FRAMES = 90000;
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
  private committed = ""; // the text of dictations that are over (Claub's own length cap ends one)
  private id = ""; // the dictation Claub is hearing now
  private current = ""; // Claub's text of it so far
  private said: ArrayBuffer[] = []; // all of it
  private sent = 0; // how many of `said` this socket was given
  private received = 0; // how many Claub has
  private reached = false; // a socket for `id` opened before: Claub says where to go on from
  private ready = false; // this socket may be given frames: `sent` is where Claub is
  private endSent = false; // on this socket
  private endReceived = false; // on this socket: the rest is Claub's to do
  private movedAt = 0; // when this socket last got somewhere
  private gainedAt = 0; // when the dictation last did, whatever the socket
  private checkedAt = 0;
  private most = 0; // the most of `said` Claub ever had
  private stalls = 0; // sockets in a row given up as stalled
  private errors = 0; // times in a row Claub could not hear it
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
      now: () => Date.now(),
      newId: randomId,
      onChange: () => undefined,
      backoffMs: BACKOFF_MS,
      stallMs: STALL_MS,
      giveUpMs: GIVE_UP_MS,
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
    this.checkedAt = this.env.now();
    this.later(CHECK_MS, () => this.check());
  }

  /** The user is done: what is heard is finished off and the state becomes `over`. */
  stop(): void {
    if (this.over || this.stopping) return;
    this.stopping = true;
    this.env.mic.close();
    this.level = 0;
    this.gainedAt = this.env.now();
    if (!this.open && !this.said.length) return this.finish(null);
    if (!this.ws) this.connect(); // skip the backoff: the user is waiting
    this.pump();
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
    this.said.push(pcm);
    this.pump();
    if (this.said.length >= MAX_KEPT_FRAMES) this.stop();
  }

  private micGone(): void {
    // The mic failed or was taken away: finish with what was heard.
    if (!this.stopping && !this.over) this.stop();
  }

  private connect(): void {
    const g = ++this.gen;
    this.open = false;
    const ws = this.env.socket(this.env.url(this.id));
    ws.binaryType = "arraybuffer";
    this.movedAt = this.env.now();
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
    this.movedAt = this.env.now();
    // A dictation Claub has never heard of starts at once; else Claub says first how much it has.
    this.ready = !this.reached;
    this.reached = true;
    this.pump();
    this.publish();
  }

  private gone(): void {
    this.drop();
    this.retry();
  }

  private onFrame(frame: DictateFrame): void {
    switch (frame.type) {
      case "received":
        this.onReceived(frame.count);
        break;
      case "partial": {
        const text = frame.text.trim();
        if (text !== this.current) this.gainedAt = this.env.now();
        this.current = text;
        break;
      }
      case "final":
        return this.heard(frame.text.trim());
      case "ended":
        if (frame.reason === "no_speech") return this.heard("");
        // Claub could not hear it (its speech recognition is down): all of it again, as a new one.
        this.drop();
        this.renew();
        this.errors++;
        this.failures++;
        if (this.stopping && this.errors >= MAX_ERRORS) return this.finish(INCOMPLETE);
        return this.retry();
      default:
        return;
    }
    this.publish();
  }

  /** Claub has the first `count` of `said`. */
  private onReceived(count: number): void {
    const known = Math.max(0, Math.min(count, this.ready ? this.sent : this.said.length));
    if (!this.ready) {
      // A new socket goes on from there: what the last one was given but did not deliver goes again.
      this.sent = known;
      this.ready = true;
      this.movedAt = this.env.now();
    } else if (known > this.received) {
      this.movedAt = this.env.now();
      this.stalls = 0;
    }
    this.received = known;
    if (known > this.most) {
      this.most = known;
      this.gainedAt = this.env.now();
    }
    if (this.endSent && known === this.said.length && !this.endReceived) {
      this.endReceived = true;
      this.movedAt = this.env.now();
    }
    this.pump();
  }

  /** That dictation is over on Claub, with `text`; what it had not received goes in a new one. */
  private heard(text: string): void {
    this.drop();
    this.committed = join(this.committed, text);
    this.current = "";
    this.said.splice(0, this.received);
    this.errors = 0;
    this.gainedAt = this.env.now();
    this.renew();
    if (this.stopping && !this.said.length) return this.finish(null);
    this.connect(); // Claub's own cap: carry on
  }

  /** What is in `said` is a new dictation, of which Claub has nothing. */
  private renew(): void {
    this.id = this.env.newId();
    this.reached = false;
    this.received = 0;
    this.most = 0;
  }

  /** Gives the socket what it may have now: the frames not yet given, then `end` once listening is over. */
  private pump(): void {
    if (!this.ready || this.ws?.readyState !== 1) return;
    while (this.sent < this.said.length && this.sent - this.received < WINDOW_FRAMES) {
      if (this.sent === this.received) this.movedAt = this.env.now(); // nothing was on its way: the wait starts here
      this.ws.send(this.said[this.sent++]);
    }
    if (this.stopping && !this.endSent && this.sent === this.said.length) {
      this.endSent = true;
      this.movedAt = this.env.now();
      this.ws.send(JSON.stringify({ type: "end" }));
    }
  }

  /** Has the socket, or the whole dictation, stopped getting anywhere? */
  private check(): void {
    if (this.over) return;
    this.later(CHECK_MS, () => this.check());
    const now = this.env.now();
    // A suspended page (a locked iPhone) tried nothing: that time doesn't count towards giving up.
    this.gainedAt += Math.max(0, now - this.checkedAt - 5 * CHECK_MS);
    this.checkedAt = now;
    if (this.stopping && now - this.gainedAt > this.env.giveUpMs) return this.finish(INCOMPLETE);
    if (!this.ws) return;
    let limit: number;
    if (this.endReceived) limit = FINAL_CHECK_MS; // Claub is recognizing: just make sure the socket is still there
    else if (!this.ready || this.sent > this.received || this.endSent) limit = this.env.stallMs * 2 ** Math.min(this.stalls, 2);
    else return; // nothing on its way
    if (now - this.movedAt <= limit) return;
    this.stalls++;
    this.drop();
    this.connect();
  }

  /** Forgets the socket, closing it. */
  private drop(): void {
    this.gen++;
    const ws = this.ws;
    this.ws = null;
    this.open = this.ready = this.endSent = this.endReceived = false;
    this.sent = 0;
    if (ws) {
      ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
      try {
        ws.close(1000);
      } catch {
        // already closed
      }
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
    this.said = [];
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
