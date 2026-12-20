// Keeps the store current: the local copy first, then the bootstrap (`/sync`) or the change feed
// (`/changes`), then the `/events` socket, its liveness watches and presence frames.
import { decode, type Call } from "@protocol";
import { Api, ApiError, NetworkError } from "./api.ts";
import type { Store } from "./store.ts";

/** The part of WebSocket the engine uses, so tests can stand in for it. */
export interface SocketLike {
  onopen: ((e: unknown) => void) | null;
  onmessage: ((e: { data: unknown }) => void) | null;
  onclose: ((e: unknown) => void) | null;
  onerror: ((e: unknown) => void) | null;
  send(data: string): void;
  close(): void;
  readyState: number;
}

export interface SyncOptions {
  socket?: (url: string) => SocketLike;
  /** Seconds before the n-th retry (0-based). */
  backoff?: (attempt: number) => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  /** This clock, in ms. */
  now?: () => number;
  /** Called once the socket has caught up (or on reconnect while already open), e.g. to flush the outbox. */
  onOnline?: () => void;
}

/**
 * Seconds before the n-th retry: doubling to 30 s, each spread over its upper half, so the tabs and
 * devices a server restart dropped do not all come back in the same instant.
 */
export function backoffDelay(attempt: number, random: () => number = Math.random): number {
  return Math.min(30, 2 ** attempt) * (0.5 + random() / 2);
}

/**
 * The events socket's liveness. The server sends nothing on its own while nothing happens (its
 * WebSocket pings are invisible to a page) but answers every `presence` frame with `presence_ack`.
 * A socket that says nothing this long after it opened, or after a presence frame, is taken for dead
 * (a connection left half open by a network switch or a sleep) and replaced.
 */
export const SOCKET_OPEN_MS = 15_000;
export const SOCKET_ACK_MS = 10_000;
/** Coming back (online, the page shown again), a socket silent this long is asked whether it lives. */
export const SOCKET_QUIET_MS = 20_000;

export interface Presence {
  device_id: string;
  conversation_id: string | null;
  visible: boolean;
  active: boolean;
}

export class Sync {
  store: Store;
  api: Api;
  private opts: Required<SyncOptions>;
  private socket: SocketLike | null = null;
  private retryTimer: unknown = null;
  private attempt = 0;
  private stopped = false;
  private connecting = false;
  private presence: Presence | null = null;
  /** Frames the current socket has delivered, and when the last one (or its opening) was. */
  private framesSeen = 0;
  private lastFrameAt = 0;
  /** Claub's view of the call ringing or up (null: none): `/sync`, `call` frames, `GET /calls/current` after a catch-up. */
  onCall: ((call: Call | null) => void) | null = null;

  constructor(store: Store, api: Api, opts: SyncOptions = {}) {
    this.store = store;
    this.api = api;
    this.opts = {
      socket: opts.socket ?? ((url) => new WebSocket(url) as unknown as SocketLike),
      backoff: opts.backoff ?? ((n) => backoffDelay(n)),
      setTimer: opts.setTimer ?? ((fn, ms) => setTimeout(fn, ms)),
      clearTimer: opts.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>)),
      now: opts.now ?? (() => Date.now()),
      onOnline: opts.onOnline ?? (() => undefined),
    };
  }

  /** Reads the local copy (the app can draw now), then goes to the network. */
  async start(): Promise<void> {
    try {
      this.store.hydrate(await this.store.persistence.load());
    } catch (e) {
      console.warn("claub: no local copy", e);
    }
    await this.connect();
  }

  stop(): void {
    this.stopped = true;
    this.opts.clearTimer(this.retryTimer);
    this.socket?.close();
    this.socket = null;
  }

  /** Catches up over REST (where an error can be read), then opens the socket at the cursor. */
  async connect(): Promise<void> {
    if (this.stopped || this.connecting) return;
    this.connecting = true;
    this.opts.clearTimer(this.retryTimer);
    if (this.store.conn !== "online") this.store.setConnection("connecting");
    try {
      if (this.store.seq === null) await this.bootstrap();
      else {
        await this.catchUp();
        void this.currentCall();
      }
      this.openSocket();
    } catch (e) {
      this.failed(e);
    } finally {
      this.connecting = false;
    }
  }

  /**
   * Try again now (the browser came back online, the page is shown again, or the user asked). A socket that
   * looks open but has been quiet a while may be dead without knowing it: it is asked (`probe`).
   */
  reconnect(): void {
    this.attempt = 0;
    if (this.socket && this.socket.readyState <= 1) {
      if (this.opts.now() - this.lastFrameAt >= SOCKET_QUIET_MS) this.probe();
      this.opts.onOnline();
      return;
    }
    void this.connect();
  }

  /** Asks the open socket for an answer (a presence frame, acknowledged); one that says nothing is replaced. */
  private probe(): void {
    const socket = this.socket;
    if (!socket) return;
    if (socket.readyState === 1 && this.presence) this.sendPresence();
    else if (socket.readyState === 1) this.dropSocket(socket); // nothing to ask with: start afresh
    // Still opening: its own watch (SOCKET_OPEN_MS) runs.
  }

  /** Replaces the socket if it delivers nothing within *ms* from now. */
  private watch(socket: SocketLike, ms: number): void {
    const seen = this.framesSeen;
    this.opts.setTimer(() => {
      if (this.socket === socket && this.framesSeen === seen && !this.stopped) this.dropSocket(socket);
    }, ms);
  }

  /** A socket taken for dead: closed, and the app catches up and opens another at once. */
  private dropSocket(socket: SocketLike): void {
    if (this.socket !== socket) return;
    this.socket = null;
    socket.close();
    this.store.setConnection("offline");
    this.attempt = 0;
    void this.connect();
  }

  private failed(e: unknown): void {
    if (e instanceof ApiError && e.status === 401) this.store.setConnection("signed_out");
    else if (e instanceof ApiError && e.status === 426) {
      this.store.setConnection("too_old");
      return; // a newer build is needed; retrying will not help
    } else this.store.setConnection("offline");
    if (!(e instanceof ApiError) && !(e instanceof NetworkError)) console.warn("claub: sync failed", e);
    this.retryLater();
  }

  private retryLater(): void {
    if (this.stopped) return;
    this.opts.clearTimer(this.retryTimer);
    this.retryTimer = this.opts.setTimer(() => void this.connect(), this.opts.backoff(this.attempt++) * 1000);
  }

  private async bootstrap(): Promise<void> {
    const sync = await this.api.get("/sync", "SyncResponse");
    this.store.bootstrap(sync);
    this.onCall?.(sync.call);
  }

  /** A call frame missed while the socket was down is not in the feed: Claub says what rings or runs now. */
  private async currentCall(): Promise<void> {
    if (!this.onCall || !this.store.server?.capabilities.includes("calls")) return;
    try {
      this.onCall((await this.api.get("/calls/current", "CurrentCallResponse")).call);
    } catch {
      // the next catch-up asks again
    }
  }

  private async catchUp(): Promise<void> {
    for (;;) {
      let page;
      try {
        page = await this.api.get("/changes", "ChangesResponse", { after: this.store.seq, limit: 1000 });
      } catch (e) {
        if (e instanceof ApiError && e.status === 410) return this.bootstrap();
        throw e;
      }
      for (const item of page.items) this.store.applyFeed(item);
      this.store.setSeq(page.seq);
      if (!page.more) return;
    }
  }

  private openSocket(): void {
    if (this.stopped) return;
    this.socket?.close();
    const base = new URL(this.api.url("/events", { after: this.store.seq }), globalThis.location?.href ?? "http://localhost/");
    base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
    const socket = this.opts.socket(base.toString());
    this.socket = socket;
    this.framesSeen = 0;
    this.lastFrameAt = this.opts.now();
    this.watch(socket, SOCKET_OPEN_MS);
    socket.onmessage = (e) => {
      if (this.socket !== socket) return;
      this.framesSeen++;
      this.lastFrameAt = this.opts.now();
      if (typeof e.data !== "string") return;
      let frame;
      try {
        frame = decode("ServerFrame", JSON.parse(e.data));
      } catch (err) {
        console.warn("claub: a frame this build cannot read", err);
        return;
      }
      switch (frame.type) {
        case "hello":
          if (frame.resync) {
            this.socket = null;
            socket.close();
            this.store.seq = null;
            void this.connect();
          } else if (this.store.server) {
            this.store.setServer({ ...this.store.server, protocol: frame.protocol, push: frame.push });
          }
          this.store.setClock(frame.now);
          break;
        case "caught_up":
          this.store.setSeq(frame.seq);
          this.attempt = 0;
          this.store.setConnection("online");
          if (this.presence) this.sendPresence();
          this.opts.onOnline();
          break;
        case "activity": this.store.applyActivity(frame); break;
        case "reply_delta": this.store.applyReplyDelta(frame); break;
        case "turn_status": this.store.applyTurnStatus(frame); break;
        case "call": this.onCall?.(frame.call); break;
        case "usage": this.store.setUsage(frame); break;
        case "presence_ack": break;
        case "_unknown": {
          // A frame this build does not know. One with a sequence is a feed item of a newer
          // type: ignored, but the cursor moves past it (every Unknown carries the raw object's `seq`).
          if (frame.seq !== null) this.store.setSeq(frame.seq);
          break;
        }
        default:
          this.store.applyFeed(frame);
          this.store.setSeq(frame.seq);
      }
    };
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.store.setConnection("offline");
      this.retryLater();
    };
    socket.onerror = () => undefined;
  }

  // ------------------------------------------------------------ presence

  /** What this device shows; sent on every change and repeated by the caller every minute. */
  setPresence(p: Presence): void {
    this.presence = p;
    this.sendPresence();
  }

  /** Sends what this device shows; the server acknowledges it, so a socket that says nothing after it is replaced. */
  private sendPresence(): void {
    const socket = this.socket;
    if (socket?.readyState !== 1 || !this.presence) return;
    socket.send(JSON.stringify({ type: "presence", ...this.presence }));
    this.watch(socket, SOCKET_ACK_MS);
  }
}
