import { describe, expect, it } from "vitest";
import type { Call } from "@protocol";
import { MicError } from "../src/call/audio.ts";
import { CallBusy, CallManager, endedText, refusal, type CallApi } from "../src/call/manager.ts";
import type { CallAudio, CallSocket } from "../src/call/session.ts";
import { ApiError } from "../src/data/api.ts";
import { encodeS16 } from "../src/call/pcm.ts";

class FakeSocket implements CallSocket {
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
    this.sent.push(data);
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    this.readyState = 3;
    this.onclose?.({});
  }
  // the server's side
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  text(o: unknown) {
    this.onmessage?.({ data: JSON.stringify(o) });
  }
  binary(bytes: Uint8Array) {
    this.onmessage?.({ data: bytes.buffer.slice(0) });
  }
  drop() {
    this.readyState = 3;
    this.onclose?.({});
  }
}

class FakeAudio implements CallAudio {
  echoCancelled = true;
  micName = null;
  opened = false;
  closed = false;
  muted = false;
  played = 0;
  onFrame: ((pcm: ArrayBuffer) => void) | null = null;
  constructor(private fail: MicError | null = null) {}
  async open() {
    if (this.fail) throw this.fail;
    this.opened = true;
  }
  start(onFrame: (pcm: ArrayBuffer) => void) {
    this.onFrame = onFrame;
  }
  play() {
    this.played++;
  }
  setMuted(m: boolean) {
    this.muted = m;
  }
  close() {
    this.closed = true;
  }
  /** One 20 ms frame from the microphone. */
  speak(pcm = new ArrayBuffer(640)) {
    this.onFrame?.(pcm);
  }
}

const call = (over: Partial<Call> = {}): Call => ({
  id: "call-1", conversation_id: "c1", topic_id: "t1", title: "Research", direction: "outgoing", state: "ringing",
  reason: null, reminder_id: null, ring_s: 45, started_at: 1000, ...over,
});

function setup(opts: { start?: (body: unknown) => Promise<Call>; current?: Call | null; mic?: MicError } = {}) {
  const sockets: FakeSocket[] = [];
  const audios: FakeAudio[] = [];
  const declined: string[] = [];
  const started: unknown[] = [];
  const timers: { fn: () => void; at: number; id: number }[] = [];
  let now = 0, nextId = 1;
  const api: CallApi = {
    start: async (body) => {
      started.push(body);
      return opts.start ? opts.start(body) : call();
    },
    decline: async (id) => void declined.push(id),
    current: async () => opts.current ?? null,
  };
  const m = new CallManager({
    api,
    audio: () => {
      const a = new FakeAudio(opts.mic ?? null);
      audios.push(a);
      return a;
    },
    audioUrl: (id) => `ws://claub/app/v2/calls/${id}/audio`,
    socket: (url) => {
      const s = new FakeSocket(url);
      sockets.push(s);
      return s;
    },
    now: () => now,
    setTimer: (fn, ms) => {
      const t = { fn, at: now + ms, id: nextId++ };
      timers.push(t);
      return t.id;
    },
    clearTimer: (id) => {
      const i = timers.findIndex((t) => t.id === id);
      if (i >= 0) timers.splice(i, 1);
    },
  });
  const advance = (ms: number) => {
    now += ms;
    for (const t of [...timers].sort((a, b) => a.at - b.at)) {
      if (t.at <= now && timers.includes(t)) {
        timers.splice(timers.indexOf(t), 1);
        t.fn();
      }
    }
  };
  return { m, sockets, audios, declined, started, advance, setNow: (n: number) => (now = n) };
}

const tick = () => new Promise((r) => setTimeout(r, 0));

describe("calling out", () => {
  it("opens the microphone, posts /calls without a device, opens the socket and sends frames only once connected", async () => {
    const t = setup();
    const v = await t.m.start({ conversationId: "c1" });
    expect(t.started).toEqual([{ conversation_id: "c1" }]);
    expect(t.audios[0].opened).toBe(true);
    expect(v.phase).toBe("connecting");
    const ws = t.sockets[0];
    expect(ws.url).toBe("ws://claub/app/v2/calls/call-1/audio");
    expect(ws.binaryType).toBe("arraybuffer");
    ws.open();
    t.audios[0].speak();
    expect(ws.sent).toHaveLength(0); // Claub drops frames before `connected`
    t.setNow(5000);
    ws.text({ type: "connected" });
    expect(t.m.view?.phase).toBe("connected");
    expect(t.m.view?.connectedAt).toBe(5000);
    t.audios[0].speak();
    t.audios[0].speak();
    expect(ws.sent).toHaveLength(2);
    expect((ws.sent[0] as ArrayBuffer).byteLength).toBe(640);
    expect(t.m.session?.framesSent).toBe(2);
  });

  it("plays what Claub sends and says the agent is speaking while it is loud", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    const ws = t.sockets[0];
    ws.open();
    ws.text({ type: "connected" });
    expect(t.m.speaking).toBe(false);
    const loud = new Uint8Array(640);
    const view = new DataView(loud.buffer);
    for (let i = 0; i < 320; i++) view.setInt16(i * 2, i % 2 ? 8000 : -8000, true);
    ws.binary(loud);
    expect(t.audios[0].played).toBe(1);
    expect(t.m.session?.framesReceived).toBe(1);
    expect(t.m.speaking).toBe(true);
    t.advance(1000);
    expect(t.m.speaking).toBe(false);
    ws.binary(new Uint8Array(640)); // silence
    expect(t.m.speaking).toBe(false);
  });

  it("the mic level is the level of the frames sent: flat when muted, before connected, and once they stop", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    const ws = t.sockets[0], s = t.m.session!;
    const tone = () => encodeS16(new Float32Array(320).fill(0.25)).buffer as ArrayBuffer;
    ws.open();
    t.audios[0].speak(tone());
    expect(s.micLevel).toBe(0); // not connected: nothing goes up
    ws.text({ type: "connected" });
    t.audios[0].speak(tone());
    expect(s.micLevel).toBeCloseTo(0.25, 2);
    t.advance(20);
    expect(s.micLevel).toBeCloseTo(0.25, 2);
    t.advance(200); // no frame since
    expect(s.micLevel).toBe(0);
    t.m.toggleMute();
    t.audios[0].speak(tone());
    expect(s.micLevel).toBe(0);
    t.m.toggleMute();
    t.audios[0].speak(tone());
    expect(s.micLevel).toBeGreaterThan(0.2);
    ws.drop();
    t.advance(200);
    expect(s.micLevel).toBe(0);
  });

  it("a muted call sends nothing", async () => {
    const t = setup();
    await t.m.start({ topicId: "t1" });
    expect(t.started).toEqual([{ topic_id: "t1" }]);
    const ws = t.sockets[0];
    ws.open();
    ws.text({ type: "connected" });
    t.m.toggleMute();
    expect(t.m.view?.muted).toBe(true);
    expect(t.audios[0].muted).toBe(true);
    t.audios[0].speak();
    expect(ws.sent).toHaveLength(0);
    t.m.toggleMute();
    t.audios[0].speak();
    expect(ws.sent).toHaveLength(1);
  });

  it("hang up sends `hangup`, then ends on Claub's `ended` and closes the microphone", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    const ws = t.sockets[0];
    ws.open();
    ws.text({ type: "connected" });
    t.m.hangup();
    expect(ws.sent).toEqual([JSON.stringify({ type: "hangup" })]);
    expect(t.m.view?.phase).toBe("connected");
    ws.text({ type: "ended", reason: "hangup" });
    expect(t.m.view?.phase).toBe("ended");
    expect(t.m.view?.reason).toBe("hangup");
    expect(ws.closed).toBe(true);
    expect(t.audios[0].closed).toBe(true);
    expect(t.m.busy).toBe(false);
    t.advance(5000);
    expect(t.m.view).toBeNull(); // the ended bar goes after a moment
  });

  it("hang up gives up waiting after 3 s", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    t.sockets[0].open();
    t.m.hangup();
    t.advance(3000);
    expect(t.m.view?.phase).toBe("ended");
    expect(t.sockets[0].closed).toBe(true);
  });

  it("hanging up before the socket opens frees Claub's slot with a decline", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    t.m.hangup();
    expect(t.m.view?.phase).toBe("ended");
    expect(t.declined).toEqual(["call-1"]);
  });

  it("Claub's `ended` ends the call with its reason", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    t.sockets[0].open();
    t.sockets[0].text({ type: "ended", reason: "error" });
    expect(t.m.view?.reason).toBe("error");
    expect(endedText("error")).toBe("Call failed");
  });

  it("a dropped socket reconnects to the same call: reconnecting, nothing sent, then connected with the same timer", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    const first = t.sockets[0];
    first.open();
    t.setNow(1000);
    first.text({ type: "connected" });
    t.advance(5000);
    first.drop(); // a network blip: no `ended`
    expect(t.m.view?.phase).toBe("reconnecting");
    t.advance(0);
    expect(t.sockets).toHaveLength(2);
    const second = t.sockets[1];
    expect(second.url).toBe(first.url);
    second.drop(); // refused while the network is still down
    t.advance(500);
    expect(t.sockets).toHaveLength(3);
    const third = t.sockets[2];
    third.open();
    t.audios[0].speak();
    expect(third.sent).toHaveLength(0); // still nothing until Claub says connected again
    third.text({ type: "connected" });
    expect(t.m.view?.phase).toBe("connected");
    expect(t.m.view?.connectedAt).toBe(1000);
    t.audios[0].speak();
    expect(third.sent).toHaveLength(1);
    first.onclose?.({}); // a late event from a replaced socket changes nothing
    expect(t.m.view?.phase).toBe("connected");
    expect(t.audios[0].closed).toBe(false);
  });

  it("a socket that cannot be reopened within 20 s ends the call lost", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    t.sockets[0].open();
    t.sockets[0].text({ type: "connected" });
    t.sockets[0].drop();
    for (let i = 0; i < 40 && t.m.view?.phase === "reconnecting"; i++) {
      t.advance(1000);
      const last = t.sockets[t.sockets.length - 1];
      if (last.readyState === 0) last.drop();
    }
    expect(t.m.view?.phase).toBe("ended");
    expect(t.m.view?.reason).toBe("lost");
    expect(endedText("lost")).toBe("Connection lost");
    expect(t.audios[0].closed).toBe(true);
  });

  it("while reconnecting, Claub's ended call ends it, and hang up ends it here", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    t.sockets[0].open();
    t.sockets[0].text({ type: "connected" });
    t.sockets[0].drop();
    t.m.serverCall(call({ state: "ended", reason: "lost" }));
    expect(t.m.view?.reason).toBe("lost");

    const u = setup();
    await u.m.start({ conversationId: "c1" });
    u.sockets[0].open();
    u.sockets[0].text({ type: "connected" });
    u.sockets[0].drop();
    u.m.hangup();
    expect(u.m.view?.phase).toBe("ended");
    expect(u.m.view?.reason).toBe("hangup");
    u.advance(30000);
    expect(u.sockets.length).toBeLessThanOrEqual(2);
  });

  it("the page going away hangs up", async () => {
    const t = setup();
    await t.m.start({ conversationId: "c1" });
    t.sockets[0].open();
    t.m.pageHide();
    expect(t.sockets[0].sent).toEqual([JSON.stringify({ type: "hangup" })]);
    expect(t.sockets[0].closed).toBe(true);
    expect(t.audios[0].closed).toBe(true);
    expect(t.m.view?.phase).toBe("ended");
  });

  it("refuses a second call here, and Claub's call_in_progress, as busy", async () => {
    const t = setup({
      start: async () => {
        throw new ApiError(409, "call_in_progress", "A call is already running.", { call: call({ id: "other", title: "Taxes" }) });
      },
    });
    const e = await t.m.start({ conversationId: "c1" }).catch((x) => x);
    expect(e).toBeInstanceOf(CallBusy);
    expect(refusal(e)).toBe("Another call is in progress, in Taxes.");
    expect(t.audios[0].closed).toBe(true); // the microphone is let go
    expect(t.m.busy).toBe(false);

    const ok = setup();
    await ok.m.start({ conversationId: "c1" });
    expect(await ok.m.start({ conversationId: "c2" }).catch((x) => x)).toBeInstanceOf(CallBusy);
  });

  it("says Claub's other refusals in words", () => {
    expect(refusal(new ApiError(409, "topic_closed", "x"))).toBe("The topic is closed. Reopen it to call.");
    expect(refusal(new ApiError(403, "no_calls", "x"))).toBe("This browser isn't set up for calls.");
    expect(refusal(new ApiError(503, "unavailable", "x"))).toBe("Calls aren't available right now.");
  });

  it("without the microphone no call is made", async () => {
    const t = setup({ mic: new MicError("denied", "Claub needs the microphone for a call.") });
    const e = await t.m.start({ conversationId: "c1" }).catch((x) => x);
    expect(e).toBeInstanceOf(MicError);
    expect(t.started).toHaveLength(0);
    expect(t.m.view).toBeNull();
  });
});

describe("incoming calls", () => {
  const incoming = call({ id: "in-1", direction: "incoming" });

  it("a ringing incoming call rings; answering opens the microphone and the socket", async () => {
    const t = setup();
    t.m.serverCall(incoming);
    expect(t.m.view?.phase).toBe("ringing");
    expect(t.audios).toHaveLength(0); // no microphone until answered
    await t.m.answer();
    expect(t.audios[0].opened).toBe(true);
    expect(t.sockets[0].url).toContain("/calls/in-1/audio");
    t.sockets[0].open();
    t.sockets[0].text({ type: "connected" });
    expect(t.m.view?.phase).toBe("connected");
    // Claub's frames about the call this tab holds are left to its socket
    t.m.serverCall({ ...incoming, state: "connected" });
    expect(t.m.view?.phase).toBe("connected");
  });

  it("outgoing calls from another device and the same call twice do not ring", () => {
    const t = setup();
    t.m.serverCall(call({ id: "phone", direction: "outgoing" }));
    expect(t.m.view).toBeNull();
    t.m.serverCall(incoming);
    t.m.serverCall(incoming);
    expect(t.m.view?.callId).toBe("in-1");
  });

  it("decline sends only the decline", () => {
    const t = setup();
    t.m.serverCall(incoming);
    t.m.decline();
    expect(t.declined).toEqual(["in-1"]);
    expect(t.m.view?.reason).toBe("declined");
    expect(t.sockets).toHaveLength(0);
    t.m.serverCall(incoming); // a late frame does not ring it again
    expect(t.m.view?.phase).toBe("ended");
  });

  it("stops ringing when answered or ended elsewhere, or when Claub has no call", () => {
    const a = setup();
    a.m.serverCall(incoming);
    a.m.serverCall({ ...incoming, state: "connected" });
    expect(a.m.view?.reason).toBe("answered_elsewhere");
    expect(endedText("answered_elsewhere")).toBe("Answered on another device");

    const b = setup();
    b.m.serverCall(incoming);
    b.m.serverCall({ ...incoming, state: "ended", reason: "unanswered" });
    expect(b.m.view?.reason).toBe("unanswered");

    const c = setup();
    c.m.serverCall(incoming);
    c.m.serverCall(null);
    expect(c.m.view?.reason).toBe("gone");
  });

  it("gives up ringing after ring_s and a grace", () => {
    const t = setup();
    t.m.serverCall(incoming);
    t.advance(45000);
    expect(t.m.view?.phase).toBe("ringing");
    t.advance(10000);
    expect(t.m.view?.reason).toBe("unanswered");
  });

  it("an answer refused at the upgrade asks Claub why: answered elsewhere, or over", async () => {
    const t = setup({ current: { ...incoming, state: "connected" } });
    t.m.serverCall(incoming);
    await t.m.answer();
    t.sockets[0].drop(); // closed before it opened
    await tick();
    expect(t.m.view?.reason).toBe("answered_elsewhere");

    const u = setup({ current: null });
    u.m.serverCall(incoming);
    await u.m.answer();
    u.sockets[0].drop();
    await tick();
    expect(u.m.view?.reason).toBe("gone");
  });

  it("hang up on a ringing call declines it", () => {
    const t = setup();
    t.m.serverCall(incoming);
    t.m.hangup();
    expect(t.declined).toEqual(["in-1"]);
  });
});
