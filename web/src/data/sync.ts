// Keeps the store current: the local copy first, then the bootstrap (`/sync`) or the change feed
// (`/changes`), then the events socket. Also the outbox (sends with client ids, repeated until the
// server answers, never duplicated), the read marks, and the requests the screens make.
import {
  decode, type Attachment, type Call, type Conversation, type LogEntry, type Message, type ModelOption, type PatchConversationRequest, type PatchSettingsRequest, type Pin, type PinKind, type ReminderAction,
  type SecretRequest, type Topic, type TopicSettings,
} from "@protocol";
import { Api, ApiError, NetworkError, uuid, type TextAnswer } from "./api.ts";
import type { Outgoing } from "./db.ts";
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

const PAGE = 50;

export class Sync {
  store: Store;
  api: Api;
  private opts: Required<SyncOptions>;
  private socket: SocketLike | null = null;
  private retryTimer: unknown = null;
  private attempt = 0;
  private stopped = false;
  private connecting = false;
  private flushing = false;
  private outboxTimer: unknown = null;
  private outboxAttempt = 0;
  private presence: Presence | null = null;
  /** Frames the current socket has delivered, and when the last one (or its opening) was. */
  private framesSeen = 0;
  private lastFrameAt = 0;
  private opening = new Map<string, Promise<void>>();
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
    this.opts.clearTimer(this.outboxTimer);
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
   * Try again now (the browser came back online, the page is shown again, or Alan asked). A socket that
   * looks open but has been quiet a while may be dead without knowing it: it is asked (`probe`).
   */
  reconnect(): void {
    this.attempt = 0;
    if (this.socket && this.socket.readyState <= 1) {
      if (this.opts.now() - this.lastFrameAt >= SOCKET_QUIET_MS) this.probe();
      void this.flush();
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
          void this.flush();
          break;
        case "activity": this.store.applyActivity(frame); break;
        case "reply_delta": this.store.applyReplyDelta(frame); break;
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

  // ------------------------------------------------------------ the outbox

  /** Queues a message in a conversation. Returns its client id. */
  send(conversationId: string, text: string, attachments: Attachment[] = []): string {
    const out: Outgoing = {
      client_id: uuid(), kind: "message", conversation_id: conversationId, topic_id: null, text, attachments,
      created_at: this.store.serverNow(), state: "pending", error: null,
    };
    this.store.enqueue(out);
    void this.flush();
    return out.client_id;
  }

  /** Queues the first message of a new conversation in a topic, starting in *startDir* and on *model* and *effort* when given. Returns its client id. */
  startConversation(topicId: string, text: string, own: { startDir?: string; model?: string; effort?: string } = {}, attachments: Attachment[] = []): string {
    const { startDir, model, effort } = own;
    const out: Outgoing = {
      client_id: uuid(), kind: "conversation", conversation_id: null, topic_id: topicId, text, attachments,
      created_at: this.store.serverNow(), state: "pending", error: null,
      ...(startDir ? { start_dir: startDir } : {}),
      ...(model ? { model_override: model } : {}),
      ...(effort ? { effort_override: effort } : {}),
    };
    this.store.enqueue(out);
    void this.flush();
    return out.client_id;
  }

  /** Queues a message without a topic (Ask): `POST /route` sends it where it belongs. Returns its client id. */
  route(text: string): string {
    const out: Outgoing = {
      client_id: uuid(), kind: "route", conversation_id: null, topic_id: null, text,
      created_at: this.store.serverNow(), state: "pending", error: null,
    };
    this.store.enqueue(out);
    void this.flush();
    return out.client_id;
  }

  retrySend(clientId: string): void {
    this.store.updateOutgoing(clientId, { state: "pending", error: null });
    void this.flush();
  }

  discardSend(clientId: string): void {
    this.store.removeOutgoing(clientId);
  }

  /**
   * Sends what is pending, oldest first. Each is repeated with the same client id until the server
   * answers: a 2xx stores it (the second and later answers are 200 with the first's body), a 4xx
   * marks it failed. No answer, or a 5xx, leaves it pending and tries again later.
   */
  async flush(): Promise<void> {
    if (this.flushing || this.stopped) return;
    this.flushing = true;
    this.opts.clearTimer(this.outboxTimer);
    try {
      for (;;) {
        const out = this.store.outbox.find((o) => o.state === "pending");
        if (!out) break;
        try {
          if (out.kind === "route") {
            const r = await this.api.post("/route", "RouteResponse", { client_id: out.client_id, text: out.text, attachments: ids(out), mode: "chat" });
            this.store.applyConversation(r.conversation);
            this.adopt(r.conversation.id, r.message);
            this.store.noteRouted(out.client_id, r.routed);
          } else if (out.kind === "conversation") {
            const r = await this.api.post("/conversations", "CreateConversationResponse",
              { topic_id: out.topic_id, client_id: out.client_id, text: out.text, attachments: ids(out), mode: "chat",
                ...(out.start_dir ? { start_dir: out.start_dir } : {}),
                ...(out.model_override ? { model_override: out.model_override } : {}),
                ...(out.effort_override ? { effort_override: out.effort_override } : {}) });
            this.store.applyConversation(r.conversation);
            this.adopt(r.conversation.id, r.message);
          } else {
            let id = out.conversation_id!;
            if (id.startsWith("new:")) {
              // Written in a conversation whose first message had not been stored yet.
              const made = this.store.created.get(id.slice(4));
              if (!made) {
                this.store.updateOutgoing(out.client_id, { state: "failed", error: "Its conversation was not created." });
                continue;
              }
              id = made;
              this.store.updateOutgoing(out.client_id, { conversation_id: id });
            }
            const r = await this.api.post(`/conversations/${id}/messages`, "SendMessageResponse",
              { client_id: out.client_id, text: out.text, attachments: ids(out) });
            this.adopt(id, r.message);
          }
          this.store.removeOutgoing(out.client_id); // normally gone already, by the message's client id
          this.outboxAttempt = 0;
        } catch (e) {
          if (e instanceof ApiError && !e.transient) {
            this.store.updateOutgoing(out.client_id, { state: "failed", error: e.message });
            continue;
          }
          if (e instanceof ApiError && e.status === 401) this.store.setConnection("signed_out");
          if (!(e instanceof ApiError) && !(e instanceof NetworkError)) {
            this.store.updateOutgoing(out.client_id, { state: "failed", error: e instanceof Error ? e.message : String(e) });
            continue;
          }
          this.outboxTimer = this.opts.setTimer(() => void this.flush(), this.opts.backoff(this.outboxAttempt++) * 1000);
          break;
        }
      }
      await this.flushReads();
    } finally {
      this.flushing = false;
    }
  }

  /** A stored message from a response: into the conversation's list, opening the list for a new one. */
  private adopt(conversationId: string, message: Message): void {
    if (!this.store.messages.has(conversationId)) {
      this.store.mergeMessages(conversationId, [], false);
      this.store.setEarlier(conversationId, "none");
    }
    this.store.applyMessage(message);
  }

  // ------------------------------------------------------------ read marks

  /** The conversation is on screen up to this message. Sent now, or when the connection is back. */
  markRead(conversationId: string, through: string): void {
    const c = this.store.conversations.get(conversationId);
    if (!c || c.read_through === through) return;
    this.store.wantRead(conversationId, through);
    void this.flushReads();
  }

  private async flushReads(): Promise<void> {
    for (const [id, through] of [...this.store.reads]) {
      try {
        const c = await this.api.post(`/conversations/${id}/read`, "Conversation", { through });
        if (this.store.reads.get(id) === through) this.store.dropRead(id);
        this.store.applyConversation(c);
      } catch (e) {
        if (e instanceof ApiError && !e.transient) this.store.dropRead(id);
        else return;
      }
    }
  }

  async markUnread(conversationId: string): Promise<void> {
    this.store.dropRead(conversationId);
    this.store.applyConversation(await this.api.post(`/conversations/${conversationId}/unread`, "Conversation"));
  }

  // ------------------------------------------------------------ a conversation's messages

  /** Opens a conversation: what the local copy has at once, then the newest page from the server. */
  openConversation(id: string): Promise<void> {
    const running = this.opening.get(id);
    if (running) return running;
    const work = (async () => {
      const store = this.store;
      if (!store.messages.has(id)) store.mergeMessages(id, await store.persistence.messages(id), false);
      try {
        const page = await this.api.get(`/conversations/${id}/messages`, "MessagesResponse", { limit: PAGE });
        const held = store.messages.get(id) ?? [];
        const oldest = page.messages[0];
        const heldOlder = oldest !== undefined && held.some((m) => m.order < oldest.order);
        store.mergeMessages(id, page.messages, true);
        // Older messages held locally came from the feed, so they join this page without a gap;
        // whether still older ones exist is settled by the first "earlier" request.
        store.setEarlier(id, heldOlder ? "more" : page.has_before ? "more" : "none");
        if (!store.conversations.has(id)) store.applyConversation(await this.api.get(`/conversations/${id}`, "Conversation"));
      } catch (e) {
        if (!(e instanceof NetworkError) && !(e instanceof ApiError && e.transient)) throw e;
        // offline: the local copy is what there is
      }
    })().finally(() => this.opening.delete(id));
    this.opening.set(id, work);
    return work;
  }

  /** The page before the oldest message held. */
  async loadEarlier(id: string): Promise<void> {
    const held = this.store.messages.get(id) ?? [];
    if (!held.length || this.store.earlier.get(id) === "none") return;
    const page = await this.api.get(`/conversations/${id}/messages`, "MessagesResponse", { before: held[0].id, limit: PAGE });
    this.store.mergeMessages(id, page.messages, true);
    this.store.setEarlier(id, page.has_before ? "more" : "none");
  }

  /** A page centred on one message (a search hit). It replaces what is held, since it may not join it. */
  async openAround(id: string, messageId: string): Promise<void> {
    const page = await this.api.get(`/conversations/${id}/messages`, "MessagesResponse", { around: messageId, limit: PAGE });
    const held = this.store.messages.get(id) ?? [];
    const joins = held.length > 0 && page.messages.some((m) => held.some((h) => h.id === m.id));
    if (!joins) this.store.messages.set(id, []);
    this.store.mergeMessages(id, page.messages, joins);
    this.store.setEarlier(id, page.has_before ? "more" : "none");
    if (page.has_after && !joins) {
      // Fill forward to the newest, so the list ends where the conversation does.
      for (let more = true, guard = 0; more && guard < 20; guard++) {
        const list = this.store.messages.get(id)!;
        const next = await this.api.get(`/conversations/${id}/messages`, "MessagesResponse", { after: list[list.length - 1].id, limit: 200 });
        this.store.mergeMessages(id, next.messages, false);
        more = next.has_after;
      }
    }
  }

  // ------------------------------------------------------------ lists the feed does not carry

  /** Conversations of a topic that are no longer live ("Older (N)", scope `all`) or in its trash ("Trash (N)"), a page at a time. */
  async olderConversations(topicId: string, cursor: string | null, scope: "all" | "trash" = "all"): Promise<string | null> {
    const page = await this.api.get("/conversations", "ConversationsResponse", { topic: topicId, scope, cursor, limit: 30 });
    for (const c of page.conversations) this.store.applyConversation(c);
    return page.next;
  }

  /** By title, the trash included. */
  async findConversations(q: string): Promise<Conversation[]> {
    const [all, trash] = await Promise.all((["all", "trash"] as const).map((scope) =>
      this.api.get("/conversations", "ConversationsResponse", { q, scope, limit: 50 })));
    return [...all.conversations, ...trash.conversations].sort((a, b) => b.last_activity_at - a.last_activity_at).slice(0, 50);
  }

  async search(q: string, conversationId?: string) {
    return (await this.api.get("/search", "SearchResponse", { q, conversation: conversationId, kinds: "message", limit: 50 })).hits;
  }

  // ------------------------------------------------------------ operations

  async interrupt(conversationId: string): Promise<boolean> {
    const stopped = (await this.api.post(`/conversations/${conversationId}/interrupt`, "InterruptResponse")).interrupted;
    if (stopped) this.store.dropLive(conversationId); // no reply will replace what was written so far
    return stopped;
  }

  /**
   * A creating POST with an Idempotency-Key, sent again with the same key when no answer came:
   * the server returns the first answer instead of creating twice.
   */
  private async createOnce<T>(send: (key: string) => Promise<T>): Promise<T> {
    const key = uuid();
    for (let attempt = 0; ; attempt++) {
      try {
        return await send(key);
      } catch (e) {
        const again = e instanceof NetworkError || (e instanceof ApiError && e.status >= 500);
        if (!again || attempt >= 2) throw e;
        await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
      }
    }
  }

  async reminderAction(id: string, action: ReminderAction, seconds?: number): Promise<void> {
    this.store.applyReminder(await this.api.post(`/reminders/${id}/actions`, "Reminder", seconds ? { action, seconds } : { action }));
  }

  /**
   * `POST /secrets/{id}` (2.18): the value a secret request asked for, or null to skip it. The value goes
   * in this one request and nowhere else: not the outbox, the drafts or the local copy.
   */
  async answerSecret(id: string, value: string | null): Promise<SecretRequest> {
    return (await this.api.post(`/secrets/${encodeURIComponent(id)}`, "AnswerSecretResponse", { value })).secret;
  }

  async togglePin(kind: PinKind, id: string): Promise<boolean> {
    const pinned = this.store.pins.some((p) => p.kind === kind && p.id === id);
    const change = pinned
      ? (await this.api.request("DELETE", `/pins/${kind}/${id}`, "PinsChange")).body
      : await this.createOnce((key) => this.api.post("/pins", "PinsChange", { kind, id }, key));
    this.store.applyPins(change);
    return !pinned;
  }

  async putPins(items: Pin[]): Promise<void> {
    this.store.applyPins((await this.api.request("PUT", "/pins", "PinsChange", { body: { items } })).body);
  }

  async createTopic(parentId: string, title: string): Promise<Topic> {
    const t = await this.createOnce((key) => this.api.post("/topics", "Topic", { parent_id: parentId, title }, key));
    this.store.applyTopic(t);
    return t;
  }

  /** The whole tree again, after an operation that changes many topics (close, reopen). */
  async refreshTopics(): Promise<void> {
    for (const t of (await this.api.get("/topics", "TopicsResponse")).topics) this.store.applyTopic(t);
  }

  async topicLog(id: string): Promise<LogEntry[]> {
    return (await this.api.get(`/topics/${id}/log`, "TopicLogResponse", { limit: 100 })).entries;
  }

  /** Models offered by Claub's configured CLI backends (protocol 2.22); empty on older servers. */
  async models(): Promise<ModelOption[]> {
    try {
      return (await this.api.get("/models", "ModelsResponse")).models;
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return [];
      throw e;
    }
  }

  /** A topic's `TOPIC.md` and its etag. */
  getInstructions(id: string): Promise<TextAnswer> {
    return this.api.text("GET", `/topics/${id}/instructions`);
  }

  /** Replaces it if it is still the version read (`If-Match`): `412` when it changed underneath, `413` when too large. */
  putInstructions(id: string, text: string, etag: string | null): Promise<TextAnswer> {
    return this.api.text("PUT", `/topics/${id}/instructions`, { body: text, ifMatch: etag ?? '""' });
  }

  /** `PATCH /settings`; its answer is applied at once (the feed brings the same). */
  async patchSettings(patch: PatchSettingsRequest): Promise<void> {
    this.store.applySettings((await this.api.request("PATCH", "/settings", "Settings", { body: patch })).body);
  }

  async patchTopic(id: string, patch: { title?: string; locked?: boolean; settings?: TopicSettings }): Promise<void> {
    this.store.applyTopic((await this.api.request("PATCH", `/topics/${id}`, "Topic", { body: patch })).body);
  }

  /** Moves (or reorders) a topic. Answers how many live conversations restart and how many start a fresh session. */
  async moveTopic(id: string, parentId: string, beforeId: string | null): Promise<{ restarts: number; fresh: number }> {
    const r = await this.api.post(`/topics/${id}/move`, "MoveTopicResponse", { parent_id: parentId, before_id: beforeId });
    this.store.applyTopic(r.topic);
    await this.refreshTopics().catch(() => undefined); // the siblings' positions changed too
    return { restarts: r.restarts, fresh: r.fresh_sessions };
  }

  /** Closes or reopens a topic and what is below it. Answers how many topics changed. */
  async setTopicClosed(id: string, closed: boolean): Promise<number> {
    const n = closed
      ? (await this.api.post(`/topics/${id}/close`, "CloseTopicResponse")).closed.length
      : (await this.api.post(`/topics/${id}/reopen`, "ReopenTopicResponse")).reopened.length;
    await this.refreshTopics().catch(() => undefined);
    return n;
  }

  async patchConversation(id: string, patch: PatchConversationRequest): Promise<void> {
    this.store.applyConversation((await this.api.request("PATCH", `/conversations/${id}`, "Conversation", { body: patch })).body);
  }

  async moveConversation(id: string, topicId: string): Promise<boolean> {
    const r = await this.api.post(`/conversations/${id}/move`, "MoveConversationResponse", { topic_id: topicId });
    this.store.applyConversation(r.conversation);
    return r.restart;
  }

  async promote(id: string, title: string): Promise<Topic> {
    const r = await this.createOnce((key) => this.api.post(`/conversations/${id}/promote`, "PromoteResponse", { title }, key));
    this.store.applyTopic(r.topic);
    this.store.applyConversation(r.conversation);
    return r.topic;
  }

  /** Into the trash, or back out of it. */
  async setConversationTrashed(id: string, trashed: boolean): Promise<void> {
    this.store.applyConversation(await this.api.post(`/conversations/${id}/${trashed ? "trash" : "restore"}`, "Conversation"));
  }

  /** 2.26: compacts its context after any running turn; a `compaction` notice comes once it ran. */
  async compactConversation(id: string): Promise<void> {
    this.store.applyConversation(await this.api.post(`/conversations/${id}/compact`, "Conversation"));
  }

  async clearConversation(id: string): Promise<void> {
    this.store.applyConversation(await this.api.post(`/conversations/${id}/clear`, "Conversation"));
  }

  async setSchedulePaused(id: string, paused: boolean): Promise<void> {
    this.store.applySchedule(await this.api.post(`/schedules/${id}/${paused ? "pause" : "resume"}`, "Schedule"));
  }
}

/** The upload ids a send names. */
function ids(out: Outgoing): string[] {
  return (out.attachments ?? []).map((a) => a.id);
}
