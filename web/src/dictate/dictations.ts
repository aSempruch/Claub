// The app's dictations, as the Android app's `Dictations`: owned by the app, not a screen, so
// leaving the conversation never stops one; only Stop and send, Cancel or the session's own cap do.
//
// - They queue (2026-12-10): one listens at a time (the microphone) and any number may be finishing
//   (Stop and send was tapped, Claub is still transcribing). Starting one while another listens stops
//   and sends that one first. They are delivered in the order they started, whatever their boxes,
//   each once every earlier one has been; `after` puts a typed message right behind one.
// - `start` opens the microphone (the only place dictation asks for it) and the session. Call it from
//   the tap itself: iOS starts audio only inside a user gesture.
// - While it listens, the box it belongs to (`key`: a conversation id, `draft:<topic>` for a new
//   conversation's first message, `ask` for Ask) shows the dictation bar instead of the message box.
// - From Stop and send the box is back and the words wait in its thread, "Transcribing…", until
//   Claub has them all; then `deliver` queues them in the outbox like a typed message. One that
//   ended before all of it was heard (`INCOMPLETE`) is not sent: what is known goes back to the box
//   (`restore`). That, and nothing heard, is said by `onNote`.
// - Typed text mixes in (2026-12-10, as on Android): `start` takes what the box held as the start of
//   the message (`joinTyped`); the bar and the waiting line show it before the words. Cancelled, or
//   ended with nothing heard, it goes back to the box (`restore`), never lost.
// - Files go with it (2026-12-10): those picked in its box before Stop and send are its own
//   (`stopped`), and it is sent once they are uploaded (`ready`; `flush` again when that changes),
//   still in its place in the queue.
// - A phone's screen that locks suspends the page: the session keeps the words and its audio, and
//   when the page is shown again the microphone is revived and the socket tried at once. While it
//   listens the screen is kept on (the Screen Wake Lock API, where the browser has it), so a phone
//   left on the table goes on hearing.
// No DOM beyond what `env` hands in, so the tests stand in for the microphone and the socket.
import { MicError } from "../call/audio.ts";
import { DictationSession, CANCELLED, INCOMPLETE, type DictateMic, type DictateSocket, type DictationState } from "./session.ts";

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

/**
 * The message of a dictation started on typed text: the typed text, a space, the dictated words. A
 * typed text ending in a new line takes no space; spaces and tabs at its end are dropped first.
 */
export function joinTyped(typed: string, dictated: string): string {
  const t = typed.replace(/[ \t]+$/, "");
  const d = dictated.trim();
  if (!t.trim()) return d;
  if (!d) return t;
  return t.endsWith("\n") ? t + d : `${t} ${d}`;
}

/** The box after a dictation's typed text went back to it: that text, then (after a space) what was typed there since. */
export function typedBack(typed: string, since: string): string {
  if (!since.trim()) return typed;
  const t = typed.replace(/[ \t]+$/, "");
  return (t.endsWith("\n") ? t : `${t} `) + since.replace(/^[ \t]+/, "");
}

/** One dictation, as the app's hooks are told of it. */
export interface DictationRef {
  /** The order they started in; also names the files that go with it. */
  id: number;
  target: DictationTarget;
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
  /** The `/dictate` socket's URL for a dictation id. */
  url: (dictation: string) => string;
  /** Queues the text for the target (the outbox). */
  deliver: (d: DictationRef, text: string) => void;
  /** Something to tell the user (the status line). */
  onNote: (text: string) => void;
  /** It stopped listening, not cancelled (Stop and send, or a failure): the files picked in its box so far are its own. */
  stopped?: (d: DictationRef) => void;
  /** Whether it may be sent now (its files are uploaded). When that may have changed, call `flush`. */
  ready?: (d: DictationRef) => boolean;
  /** The typed text it started with goes back to its box: it was cancelled, heard nothing or never started. With the words known, when not all of it could be heard. */
  restore?: (d: DictationRef, typed: string) => void;
  /** The dictation is over: after [deliver] (and its followers) when it heard something, and when it heard nothing, failed or was cancelled. */
  ended?: (d: DictationRef) => void;
  onChange: () => void;
  socket?: (url: string) => DictateSocket;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  /** Keeps the screen on while listening; returns its release. */
  keepAwake?: () => Promise<(() => void) | null>;
}

export interface ActiveDictation {
  /** Orders them: the order they started, which is the order they are sent in. */
  id: number;
  target: DictationTarget;
  key: string;
  state: DictationState;
}

/** A message waiting for a dictation: sent right after it, before the next one. */
export type Follower = () => void;

interface Entry extends ActiveDictation {
  session: DictationSession | null;
  /** What the box held when it started: the start of its message. */
  typed: string;
  /** How it ended; it is delivered once every earlier one has been. */
  over: { text: string; reason: string | null } | null;
  followers: Follower[];
}

export class Dictations {
  /** The dictation listening (or whose microphone is being opened: `starting`), or null. */
  active: ActiveDictation | null = null;
  starting = false;
  /** Every dictation not yet delivered, in the order they started (and are sent). */
  queue: ActiveDictation[] = [];
  private entries: Entry[] = [];
  private listening: Entry | null = null;
  private audio: DictationAudio | null = null;
  private awake: (() => void) | null = null;
  private nextId = 1;

  constructor(private env: DictationsEnv) {}

  /** The dictation listening in the box `key`, if one is. */
  of(key: string): ActiveDictation | null {
    return this.active?.key === key ? this.active : null;
  }

  /** The box's dictations after Stop and send: being transcribed, or waiting for earlier ones to be sent. */
  waiting(key: string): ActiveDictation[] {
    return this.queue.filter((d) => d.key === key && d !== this.active);
  }

  /**
   * Queues `send` right after the last dictation of any of `keys` still to be sent (a message typed
   * while its words are being transcribed goes after them). Its id, or null when none of `keys`
   * has one: send it now.
   */
  after(keys: string[], send: Follower): number | null {
    const last = [...this.entries].reverse().find((e) => keys.includes(e.key));
    if (!last) return null;
    last.followers.push(send);
    return last.id;
  }

  /** How loud the microphone is now, 0 to 1. */
  get level(): number {
    return this.listening?.session?.level ?? 0;
  }

  /**
   * Starts dictating for `target`, at the end of the queue; false when it did not start (the
   * microphone was refused, or another is still being opened). One listening now is stopped and
   * sent first: one microphone.
   */
  async start(target: DictationTarget, typed = ""): Promise<boolean> {
    if (this.starting) return false;
    this.listening?.session?.stop();
    this.starting = true;
    if (!typed.trim()) typed = "";
    const entry: Entry = {
      id: this.nextId++, target, key: targetKey(target), session: null, typed, over: null, followers: [],
      state: { phase: "listening", text: joinTyped(typed, ""), connected: false },
    };
    this.entries.push(entry);
    this.listening = entry;
    this.publish();
    const audio = this.env.audio();
    try {
      await audio.open();
    } catch (e) {
      audio.close();
      if (this.listening !== entry) return false; // cancelled meanwhile: nothing to say
      this.starting = false;
      this.drop(entry);
      this.env.onNote(e instanceof MicError || e instanceof Error ? e.message : "The microphone didn't start.");
      return false;
    }
    if (this.listening !== entry) {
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
      setTimer: this.env.setTimer,
      clearTimer: this.env.clearTimer,
      onChange: () => this.changed(entry),
    });
    entry.session = session;
    session.start();
    void this.keepAwake();
    return true;
  }

  /** Stop and send: the mic closes and the words are sent once Claub has them all (and the ones before them). */
  stop(): void {
    this.listening?.session?.stop();
  }

  /** Drops the listening dictation. */
  cancel(): void {
    const entry = this.listening;
    if (!entry) return;
    if (!entry.session) {
      this.starting = false;
      this.drop(entry);
      return;
    }
    entry.session.cancel();
  }

  /** The page is shown again (after a locked screen or another app): revive the mic, retry the sockets. */
  resume(): void {
    if (this.listening?.session) this.audio?.revive?.();
    for (const e of this.entries) e.session?.retryNow();
    if (this.active?.state.phase === "listening" && this.listening?.session) {
      this.letSleep(); // the browser let the lock go when the page was hidden
      void this.keepAwake();
    }
  }

  private changed(entry: Entry): void {
    const session = entry.session!;
    const state = session.state;
    if (this.listening === entry && state.phase !== "listening") {
      this.listening = null;
      this.audio = null;
      this.letSleep();
      if (!(state.phase === "over" && state.reason === CANCELLED)) this.env.stopped?.(this.ref(entry));
    }
    if (state.phase !== "over") {
      entry.state = { ...state, text: joinTyped(entry.typed, state.text) };
      this.publish();
      return;
    }
    entry.session = null;
    const heard = state.text.trim();
    entry.over = { text: heard ? joinTyped(entry.typed, heard).trim() : "", reason: state.reason };
    if (state.reason === INCOMPLETE && heard) {
      this.env.restore?.(this.ref(entry), entry.over.text);
      entry.over.text = "";
    } else if (!heard) this.giveBack(entry);
    // Ended: waits here, its words shown, for the ones before it (and for its files).
    entry.state = { phase: "finishing", text: joinTyped(entry.typed, state.text) };
    this.flush();
  }

  /** Takes a dictation that never started off the queue. */
  private drop(entry: Entry): void {
    if (this.listening === entry) this.listening = null;
    entry.over = { text: "", reason: CANCELLED };
    this.giveBack(entry);
    this.flush();
  }

  /** Its typed text goes back to its box, at once: nothing of it will be sent. */
  private giveBack(entry: Entry): void {
    if (entry.typed) this.env.restore?.(this.ref(entry), entry.typed);
  }

  private ref(entry: Entry): DictationRef {
    return { id: entry.id, target: entry.target };
  }

  /**
   * Sends the ended dictations at the head of the queue, in order, each followed by what waits for
   * it; one with words to send waits there until it is `ready` (its files are uploaded). Call it
   * again when that may have changed.
   */
  flush(): void {
    if (this.flushing) return; // asked again from a delivery: the loop below goes on with the next
    this.flushing = true;
    try {
      this.sendReady();
    } finally {
      this.flushing = false;
    }
    this.publish();
  }

  private flushing = false;

  private sendReady(): void {
    for (;;) {
      const entry = this.entries[0];
      if (!entry?.over) break;
      const { text, reason } = entry.over;
      const sends = reason !== CANCELLED && !!text;
      if (sends && this.env.ready && !this.env.ready(this.ref(entry))) break;
      this.entries.shift();
      if (sends) {
        try {
          this.env.deliver(this.ref(entry), text);
        } catch (e) {
          this.env.onNote(`The dictated message was not sent: ${e instanceof Error ? e.message : String(e)}`);
        }
      } else if (reason !== CANCELLED) this.env.onNote(reason === INCOMPLETE ? "Claub couldn't be reached to hear all of the dictation, so it wasn't sent." : "Nothing was heard.");
      for (const send of entry.followers) send();
      this.env.ended?.(this.ref(entry));
    }
  }

  private publish(): void {
    // One that ended with nothing to send leaves the screen at once (it keeps its place for what waits behind it).
    const shown = this.entries.filter((e) => !e.over || (e.over.reason !== CANCELLED && e.over.text));
    this.queue = shown.map(({ id, target, key, state }) => ({ id, target, key, state }));
    const l = this.listening;
    this.active = l ? this.queue.find((d) => d.id === l.id) ?? null : null;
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
