// The app's one dictation, as the Android app's `Dictations`: owned by the app, not a screen, so
// leaving the conversation never stops it; only Stop and send, Cancel or the session's own cap do.
//
// - `start` opens the microphone (the only place dictation asks for it) and the session. Call it from
//   the tap itself: iOS starts audio only inside a user gesture.
// - While it listens, the box it belongs to (`key`: a conversation id, `draft:<topic>` for a new
//   conversation's first message, `ask` for Ask) shows the dictation bar instead of the message box.
// - From Stop and send the box is back and the words wait in its thread, "Transcribing…", until
//   Claub has them all; then `deliver` queues them in the outbox like a typed message. Whatever was
//   heard is sent, also when it ended early. Nothing heard, or a failure, is said by `onNote`.
// - A phone's screen that locks suspends the page: the session keeps the words and its audio, and
//   when the page is shown again the microphone is revived and the socket tried at once. While it
//   listens the screen is kept on (the Screen Wake Lock API, where the browser has it), so a phone
//   left on the table goes on hearing.
// No DOM beyond what `env` hands in, so the tests stand in for the microphone and the socket.
import { MicError } from "../call/audio.ts";
import { DictationSession, CANCELLED, type DictateMic, type DictateSocket, type DictationState } from "./session.ts";

/** Where a dictated message goes. */
export type DictationTarget =
  | { kind: "conversation"; id: string }
  /** The first message of a new conversation in `topicId` (the box `draft:<topicId>`). */
  | { kind: "new"; topicId: string }
  /** A message with no topic: the router places it (Ask). */
  | { kind: "ask" };

export function targetKey(t: DictationTarget): string {
  return t.kind === "conversation" ? t.id : t.kind === "new" ? `draft:${t.topicId}` : "ask";
}

/** The microphone for one dictation: opened from the tap, then started by the session. */
export interface DictationAudio {
  open(): Promise<void>;
  start(onFrame: (pcm: ArrayBuffer) => void): void;
  close(): void;
  revive?(): void;
}

export interface DictationsEnv {
  audio: () => DictationAudio;
  /** The `/dictate` socket's URL for a dictation id (null: none). */
  url: (dictation: string | null) => string;
  /** Whether the server resumes named dictations (`dictate_resume`). */
  resumable: () => boolean;
  /** Queues the text for the target (the outbox). */
  deliver: (target: DictationTarget, text: string) => void;
  /** Something to tell the user (the status line). */
  onNote: (text: string) => void;
  /** The dictation is over: after [deliver] when it heard something, and when it heard nothing, failed or was cancelled. */
  ended?: (target: DictationTarget) => void;
  onChange: () => void;
  socket?: (url: string) => DictateSocket;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  /** Keeps the screen on while listening; returns its release. */
  keepAwake?: () => Promise<(() => void) | null>;
}

export interface ActiveDictation {
  target: DictationTarget;
  key: string;
  state: DictationState;
}

export class Dictations {
  /** The running dictation, or null. `starting`: the microphone is being opened. */
  active: ActiveDictation | null = null;
  starting = false;
  private session: DictationSession | null = null;
  private audio: DictationAudio | null = null;
  private awake: (() => void) | null = null;
  private attempts = 0;

  constructor(private env: DictationsEnv) {}

  /** The dictation of the box `key`, if one is running for it. */
  of(key: string): ActiveDictation | null {
    return this.active?.key === key ? this.active : null;
  }

  /** How loud the microphone is now, 0 to 1. */
  get level(): number {
    return this.session?.level ?? 0;
  }

  /** Starts dictating for `target`; false when one is already running (or starting). */
  async start(target: DictationTarget): Promise<boolean> {
    if (this.session || this.starting) return false;
    this.starting = true;
    const attempt = ++this.attempts;
    const key = targetKey(target);
    this.active = { target, key, state: { phase: "listening", text: "", connected: false } };
    this.env.onChange();
    const audio = this.env.audio();
    try {
      await audio.open();
    } catch (e) {
      audio.close();
      if (attempt !== this.attempts || !this.starting) return false; // cancelled meanwhile: nothing to say
      this.starting = false;
      this.active = null;
      this.env.onNote(e instanceof MicError || e instanceof Error ? e.message : "The microphone didn't start.");
      this.env.onChange();
      return false;
    }
    if (!this.starting || attempt !== this.attempts) {
      // Cancelled while the microphone was being asked for.
      audio.close();
      return false;
    }
    this.starting = false;
    this.audio = audio;
    const mic: DictateMic = {
      start: (onFrame) => audio.start(onFrame),
      close: () => audio.close(),
    };
    const session = new DictationSession({
      url: this.env.url,
      socket: this.env.socket,
      mic,
      resumable: this.env.resumable(),
      setTimer: this.env.setTimer,
      clearTimer: this.env.clearTimer,
      onChange: () => this.changed(target, key, session),
    });
    this.session = session;
    session.start();
    void this.keepAwake();
    return true;
  }

  /** Stop and send: the mic closes and the words are sent once Claub has them all. */
  stop(): void {
    this.session?.stop();
  }

  cancel(): void {
    if (this.starting) {
      this.starting = false;
      this.active = null;
      this.env.onChange();
      return;
    }
    this.session?.cancel();
  }

  /** The page is shown again (after a locked screen or another app): revive the mic, retry the socket. */
  resume(): void {
    if (!this.session) return;
    this.audio?.revive?.();
    this.session.retryNow();
    if (this.active?.state.phase === "listening") {
      this.letSleep(); // the browser let the lock go when the page was hidden
      void this.keepAwake();
    }
  }

  private changed(target: DictationTarget, key: string, session: DictationSession): void {
    if (session !== this.session) return;
    const state = session.state;
    if (state.phase !== "listening") this.letSleep();
    if (state.phase !== "over") {
      this.active = { target, key, state };
      this.env.onChange();
      return;
    }
    this.session = null;
    this.audio = null;
    this.active = null;
    if (state.reason !== CANCELLED) {
      if (state.text.trim()) {
        try {
          this.env.deliver(target, state.text.trim());
        } catch (e) {
          this.env.onNote(`The dictated message was not sent: ${e instanceof Error ? e.message : String(e)}`);
        }
      } else this.env.onNote("Nothing was heard.");
    }
    this.env.ended?.(target);
    this.env.onChange();
  }

  private async keepAwake(): Promise<void> {
    if (this.awake || !this.env.keepAwake) return;
    try {
      const release = await this.env.keepAwake();
      if (!release) return;
      if (this.active?.state.phase !== "listening" || this.awake) return release();
      this.awake = release;
    } catch {
      // not allowed now (a hidden page): tried again when it is shown
    }
  }

  private letSleep(): void {
    const release = this.awake;
    this.awake = null;
    release?.();
  }
}

/** The Screen Wake Lock, where the browser has it: keeps a phone's screen on while dictating. */
export async function screenWakeLock(): Promise<(() => void) | null> {
  const wl = (navigator as Navigator & { wakeLock?: { request(type: "screen"): Promise<{ release(): Promise<void> }> } }).wakeLock;
  if (!wl) return null;
  const lock = await wl.request("screen");
  return () => void lock.release().catch(() => undefined);
}
