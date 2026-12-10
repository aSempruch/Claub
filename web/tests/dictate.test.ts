import { describe, expect, it } from "vitest";
import { CUT_SHORT, DictationSession, type DictateMic, type DictateSocket } from "../src/dictate/session.ts";
import { Dictations, targetKey, type DictationAudio, type DictationTarget } from "../src/dictate/dictations.ts";
import { MicError } from "../src/call/audio.ts";

class FakeSocket implements DictateSocket {
  binaryType = "blob";
  onopen: ((e: unknown) => void) | null = null;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  onclose: ((e: unknown) => void) | null = null;
  onerror: ((e: unknown) => void) | null = null;
  readyState = 0;
  sent: (string | ArrayBuffer)[] = [];
  closed = false;
  constructor(readonly url: string) {}
  send(data: string | ArrayBuffer) {
    if (this.readyState !== 1) throw new Error("not open");
    this.sent.push(data);
  }
  close() {
    this.closed = true;
    this.readyState = 3;
  }
  // the server's side
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  text(o: unknown) {
    this.onmessage?.({ data: JSON.stringify(o) });
  }
  drop() {
    this.readyState = 3;
    this.onclose?.({});
  }
  get audio() {
    return this.sent.filter((d) => typeof d !== "string").length;
  }
  get ends() {
    return this.sent.filter((d) => d === '{"type":"end"}').length;
  }
}

class Clock {
  now = 0;
  private timers: { at: number; fn: () => void; h: number }[] = [];
  private next = 1;
  set = (fn: () => void, ms: number) => {
    const h = this.next++;
    this.timers.push({ at: this.now + ms, fn, h });
    return h;
  };
  clear = (h: unknown) => {
    this.timers = this.timers.filter((t) => t.h !== h);
  };
  advance(ms: number) {
    const until = this.now + ms;
    for (;;) {
      this.timers.sort((a, b) => a.at - b.at);
      const t = this.timers[0];
      if (!t || t.at > until) break;
      this.timers.shift();
      this.now = t.at;
      t.fn();
    }
    this.now = until;
  }
}

class FakeMic implements DictateMic {
  onFrame: ((pcm: ArrayBuffer) => void) | null = null;
  closed = false;
  start(onFrame: (pcm: ArrayBuffer) => void) {
    this.onFrame = onFrame;
  }
  close() {
    this.closed = true;
  }
  speak(n = 1) {
    for (let i = 0; i < n; i++) this.onFrame?.(new ArrayBuffer(640));
  }
}

function setup(resumable = false) {
  const sockets: FakeSocket[] = [];
  const clock = new Clock();
  const mic = new FakeMic();
  let ids = 0;
  const session = new DictationSession({
    url: (id) => `wss://x/app/v2/dictate${id ? `?dictation=${id}` : ""}`,
    socket: (url) => {
      const s = new FakeSocket(url);
      sockets.push(s);
      return s;
    },
    mic, resumable, setTimer: clock.set, clearTimer: clock.clear, newId: () => `d${++ids}`,
  });
  session.start();
  return { session, sockets, clock, mic, last: () => sockets[sockets.length - 1] };
}

describe("DictationSession", () => {
  it("streams the mic, shows partials and sends the final after Stop", () => {
    const { session, sockets, mic, last } = setup();
    expect(sockets).toHaveLength(1);
    expect(last().url).toBe("wss://x/app/v2/dictate");
    mic.speak(3); // before the socket opens: kept
    expect(session.state).toEqual({ phase: "listening", text: "", connected: false });
    last().open();
    expect(last().audio).toBe(3);
    expect(session.state).toMatchObject({ connected: true });
    mic.speak(2);
    expect(last().audio).toBe(5);
    last().text({ type: "partial", text: " hello there " });
    expect(session.text).toBe("hello there");
    session.stop();
    expect(mic.closed).toBe(true);
    expect(last().ends).toBe(1);
    expect(session.state.phase).toBe("finishing");
    mic.speak(1); // nothing after Stop
    expect(last().audio).toBe(5);
    last().text({ type: "final", text: "hello there, world" });
    expect(session.state).toEqual({ phase: "over", text: "hello there, world", reason: null });
  });

  it("keeps the words and the audio across a dropped socket, and reconnects with backoff", () => {
    const { session, sockets, clock, mic, last } = setup();
    last().open();
    last().text({ type: "partial", text: "first part" });
    last().drop();
    expect(session.state).toMatchObject({ connected: false, text: "first part" });
    mic.speak(4); // waits here
    clock.advance(499);
    expect(sockets).toHaveLength(1);
    clock.advance(1);
    expect(sockets).toHaveLength(2);
    last().open();
    expect(last().audio).toBe(4);
    last().text({ type: "partial", text: "second" });
    expect(session.text).toBe("first part second");
    session.stop();
    last().text({ type: "final", text: "second part" });
    expect(session.state).toMatchObject({ phase: "over", text: "first part second part" });
  });

  it("resuming, every socket names the dictation and Claub's text replaces what was shown", () => {
    const { session, sockets, clock, last } = setup(true);
    expect(last().url).toBe("wss://x/app/v2/dictate?dictation=d1");
    last().open();
    last().text({ type: "partial", text: "one two" });
    last().drop();
    clock.advance(500);
    expect(sockets).toHaveLength(2);
    expect(last().url).toBe("wss://x/app/v2/dictate?dictation=d1");
    last().open();
    last().text({ type: "partial", text: "one two three" });
    expect(session.text).toBe("one two three");
    // a drop after Stop asks for the final again
    session.stop();
    last().drop();
    expect(session.state.phase).toBe("finishing");
    clock.advance(500);
    last().open();
    expect(last().ends).toBe(1);
    last().text({ type: "final", text: "one two three four" });
    expect(session.state).toMatchObject({ phase: "over", text: "one two three four" });
  });

  it("resuming, no final in time sends what is known, cut short", () => {
    const { session, clock, last } = setup(true);
    last().open();
    last().text({ type: "partial", text: "most of it" });
    session.stop();
    clock.advance(4 * 60000);
    expect(session.state).toEqual({ phase: "over", text: `most of it ${CUT_SHORT}`, reason: null });
  });

  it("not resuming, no final in time sends what is known", () => {
    const { session, clock, last } = setup();
    last().open();
    last().text({ type: "partial", text: "most of it" });
    session.stop();
    clock.advance(20000);
    expect(session.state).toEqual({ phase: "over", text: "most of it", reason: null });
  });

  it("Stop with nothing heard and no socket ends at once with no text", () => {
    const { session } = setup();
    session.stop();
    expect(session.state).toEqual({ phase: "over", text: "", reason: null });
  });

  it("Stop while the socket is down sends the waiting audio on a new socket at once", () => {
    const { session, sockets, mic, last } = setup();
    last().drop();
    mic.speak(3);
    session.stop();
    expect(sockets).toHaveLength(2);
    last().open();
    expect(last().audio).toBe(3);
    expect(last().ends).toBe(1);
    last().text({ type: "final", text: "words" });
    expect(session.state).toMatchObject({ phase: "over", text: "words" });
  });

  it("Claub's own cap (a final before Stop) carries on on a new socket", () => {
    const { session, sockets, last } = setup(true);
    last().open();
    last().text({ type: "final", text: "ten minutes of it" });
    expect(sockets).toHaveLength(2);
    expect(last().url).toBe("wss://x/app/v2/dictate?dictation=d2");
    last().open();
    last().text({ type: "partial", text: "more" });
    expect(session.text).toBe("ten minutes of it more");
  });

  it("an error from Claub keeps going; no speech after Stop ends", () => {
    const { session, sockets, clock, last } = setup();
    last().open();
    last().text({ type: "ended", reason: "error" });
    clock.advance(999); // the error counts as a failure: the second wait
    expect(sockets).toHaveLength(1);
    clock.advance(1);
    expect(sockets).toHaveLength(2);
    last().open();
    session.stop();
    last().text({ type: "ended", reason: "no_speech" });
    expect(session.state).toEqual({ phase: "over", text: "", reason: null });
  });

  it("Cancel drops everything", () => {
    const { session, mic, last } = setup();
    last().open();
    last().text({ type: "partial", text: "never mind" });
    session.cancel();
    expect(session.state).toEqual({ phase: "over", text: "", reason: "cancelled" });
    expect(mic.closed).toBe(true);
    expect(last().closed).toBe(true);
  });

  it("measures the mic's level and lets it fall", () => {
    const { session, mic } = setup();
    const loud = new Int16Array(320).fill(8000);
    mic.onFrame!(loud.buffer);
    const at = session.level;
    expect(at).toBeGreaterThan(0.5);
    mic.speak(1); // silence
    expect(session.level).toBeCloseTo(at * 0.8);
    session.stop();
    expect(session.level).toBe(0);
  });
});

class FakeAudio implements DictationAudio {
  onFrame: ((pcm: ArrayBuffer) => void) | null = null;
  closed = false;
  revived = 0;
  constructor(private fail: Error | null = null) {}
  async open() {
    if (this.fail) throw this.fail;
  }
  start(onFrame: (pcm: ArrayBuffer) => void) {
    this.onFrame = onFrame;
  }
  close() {
    this.closed = true;
  }
  revive() {
    this.revived++;
  }
}

function controller(audio = new FakeAudio()) {
  const sockets: FakeSocket[] = [];
  const clock = new Clock();
  const delivered: [DictationTarget, string][] = [];
  const notes: string[] = [];
  let awake = 0;
  const d = new Dictations({
    audio: () => audio,
    url: (id) => `wss://x/dictate?dictation=${id}`,
    resumable: () => true,
    deliver: (t, text) => delivered.push([t, text]),
    onNote: (t) => notes.push(t),
    onChange: () => undefined,
    socket: (url) => {
      const s = new FakeSocket(url);
      sockets.push(s);
      return s;
    },
    setTimer: clock.set, clearTimer: clock.clear,
    keepAwake: async () => {
      awake++;
      return () => void awake--;
    },
  });
  return { d, sockets, clock, delivered, notes, audio, awake: () => awake, last: () => sockets[sockets.length - 1] };
}

describe("Dictations", () => {
  it("the box shows it, and the text is delivered to its target", async () => {
    const { d, delivered, audio, awake, last } = controller();
    const target: DictationTarget = { kind: "new", topicId: "t1" };
    expect(targetKey(target)).toBe("draft:t1");
    expect(await d.start(target)).toBe(true);
    expect(d.of("draft:t1")?.state.phase).toBe("listening");
    expect(d.of("c1")).toBeNull();
    expect(awake()).toBe(1);
    last().open();
    audio.onFrame!(new ArrayBuffer(640));
    last().text({ type: "partial", text: "buy milk" });
    expect(d.of("draft:t1")?.state.text).toBe("buy milk");
    d.stop();
    expect(d.of("draft:t1")).toBeNull(); // the box is back
    expect(d.waiting("draft:t1").map((w) => w.state.phase)).toEqual(["finishing"]);
    expect(awake()).toBe(0);
    last().text({ type: "final", text: "buy milk and eggs" });
    expect(delivered).toEqual([[target, "buy milk and eggs"]]);
    expect(d.active).toBeNull();
    expect(audio.closed).toBe(true);
  });

  it("nothing heard is said, not sent; Cancel sends nothing", async () => {
    const { d, delivered, notes } = controller();
    await d.start({ kind: "ask" });
    d.stop();
    expect(notes).toEqual(["Nothing was heard."]);
    await d.start({ kind: "conversation", id: "c1" });
    d.cancel();
    expect(delivered).toEqual([]);
    expect(notes).toHaveLength(1);
    expect(d.active).toBeNull();
  });

  it("a refused microphone is said and nothing runs", async () => {
    const { d, notes, sockets } = controller(new FakeAudio(new MicError("denied", "Claub needs the microphone for dictation.")));
    expect(await d.start({ kind: "ask" })).toBe(false);
    expect(notes).toEqual(["Claub needs the microphone for dictation."]);
    expect(sockets).toHaveLength(0);
    expect(d.active).toBeNull();
  });

  it("the page shown again revives the mic and retries the socket at once", async () => {
    const { d, sockets, audio, last } = controller();
    await d.start({ kind: "conversation", id: "c1" });
    last().open();
    last().drop();
    expect(sockets).toHaveLength(1);
    d.resume();
    expect(audio.revived).toBe(1);
    expect(sockets).toHaveLength(2);
  });
});

describe("Dictations, queued", () => {
  it("a second one started while the first is transcribing is sent after it", async () => {
    const { d, delivered, sockets } = controller();
    await d.start({ kind: "conversation", id: "c1" });
    sockets[0].open();
    sockets[0].text({ type: "partial", text: "first" });
    d.stop();
    expect(d.active).toBeNull();
    expect(await d.start({ kind: "conversation", id: "c2" })).toBe(true);
    sockets[1].open();
    sockets[1].text({ type: "partial", text: "second" });
    d.stop();
    expect(d.waiting("c1").map((w) => w.state.text)).toEqual(["first"]);
    // The second is transcribed first, but waits, its words shown, for the first.
    sockets[1].text({ type: "final", text: "Second." });
    expect(delivered).toEqual([]);
    expect(d.waiting("c2").map((w) => w.state.text)).toEqual(["Second."]);
    sockets[0].text({ type: "final", text: "First." });
    expect(delivered.map(([t, text]) => [targetKey(t), text])).toEqual([["c1", "First."], ["c2", "Second."]]);
    expect(d.queue).toEqual([]);
  });

  it("starting while one listens stops and sends that one first", async () => {
    const { d, delivered, sockets } = controller();
    await d.start({ kind: "conversation", id: "c1" });
    sockets[0].open();
    sockets[0].text({ type: "partial", text: "one" });
    await d.start({ kind: "conversation", id: "c2" });
    expect(sockets[0].ends).toBe(1);
    expect(d.of("c2")?.state.phase).toBe("listening");
    expect(d.waiting("c1")).toHaveLength(1);
    // Cancelled while the first is still transcribing: gone at once.
    d.cancel();
    expect(d.active).toBeNull();
    expect(d.queue.map((q) => q.key)).toEqual(["c1"]);
    sockets[0].text({ type: "final", text: "One." });
    expect(delivered.map(([t, text]) => [targetKey(t), text])).toEqual([["c1", "One."]]);
    expect(d.queue).toEqual([]);
    expect(delivered).toHaveLength(1);
  });

  it("a message held for a dictation goes right after it, before the next", async () => {
    const { d, delivered, sockets } = controller();
    const sent: string[] = [];
    await d.start({ kind: "conversation", id: "c1" });
    sockets[0].open();
    sockets[0].text({ type: "partial", text: "first" });
    d.stop();
    expect(d.after(["c9"], () => undefined)).toBeNull();
    expect(d.after(["c1"], () => sent.push(`typed after ${delivered.length}`))).toBe(d.queue[0].id);
    await d.start({ kind: "conversation", id: "c2" });
    sockets[1].open();
    sockets[1].text({ type: "partial", text: "second" });
    d.stop();
    sockets[1].text({ type: "final", text: "Second." });
    expect(sent).toEqual([]);
    sockets[0].text({ type: "final", text: "First." });
    expect(sent).toEqual(["typed after 1"]);
    expect(delivered).toHaveLength(2);
  });
});

describe("Dictations, starting", () => {
  it("a Cancel while the microphone opens, then a new start: only the new one runs", async () => {
    let release: (() => void) | null = null;
    const slow: DictationAudio & { closed: boolean } = {
      closed: false,
      open: () => new Promise<void>((r) => { release = r; }),
      start: () => undefined,
      close() { this.closed = true; },
    };
    const fast = new FakeAudio();
    const queue = [slow, fast];
    const sockets: FakeSocket[] = [];
    const d = new Dictations({
      audio: () => queue.shift()!,
      url: () => "wss://x/dictate", resumable: () => false, deliver: () => undefined, onNote: () => undefined, onChange: () => undefined,
      socket: (url) => { const s = new FakeSocket(url); sockets.push(s); return s; },
    });
    const first = d.start({ kind: "ask" });
    expect(d.starting).toBe(true);
    d.cancel();
    expect(d.active).toBeNull();
    expect(await d.start({ kind: "conversation", id: "c1" })).toBe(true);
    release!();
    expect(await first).toBe(false);
    expect(slow.closed).toBe(true);
    expect(sockets).toHaveLength(1);
    expect(d.of("c1")?.state.phase).toBe("listening");
  });
});
