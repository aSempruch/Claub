// What the app knows: the server's resources as they are now, plus what is the client's own (the
// outbox, drafts, read marks not yet sent, the running turns' live activity). Feed items are
// state, not events, so applying one twice or out of order is safe: the higher `seq` wins.
import type {
  ActivityFrame, ActivityItem, Conversation, FeedItem, Message, ModelOption, Pin, PinsChange, Reminder, ReplyDeltaFrame, Routed, Schedule, TurnStatusFrame,
  Server, Settings, SyncResponse, Topic, UsageFrame,
} from "@protocol";
import { applyPinnedModels } from "../model/modelinfo.ts";
import { NoPersistence, type Outgoing, type Persistence, type Snapshot } from "./db.ts";

export type Connection =
  | "starting"      // nothing tried yet
  | "connecting"    // catching up or opening the socket
  | "online"        // caught up, live
  | "offline"       // no answer; retrying
  | "signed_out"    // 401: the session ended (Cloudflare Access wants a new login)
  | "too_old";      // 426: this build is no longer served

/** What a running turn is doing; from the socket's ephemeral frames, never stored. */
export interface LiveTurn {
  turn_id: string;
  items: ActivityItem[];
  /** The tool calls without a result yet (2.48), the one under way first; the rest may be waiting for it. */
  running: string[];
  /** The reply as it is written; replaced by the stored message. */
  text: string;
  /** When this client first saw the turn. */
  seen_at: number;
  /** The conversation went idle before its stored reply arrived: the text stays until the reply replaces it. */
  ended?: boolean;
  /** When it ended (this clock); a reply that never comes (a stop, a failure) stops being shown after a while. */
  ended_at?: number;
  /** What the turn waits on, from a local model's server (2.42 `turn_status`): "Waking the PC", "Reading the
   *  prompt · …". Shown in place of "Thinking…"; gone when cleared or the turn ends. */
  status?: { text: string; phase: string | null; progress: number | null } | null;
}

/** Where a routed send went, as the answer to `POST /route` said. */
export interface RoutedNote {
  routed: Routed;
  client_id: string;
  at: number;
}

/** Whether a conversation has messages older than the oldest held. */
export type Earlier = "unknown" | "more" | "none";

export class Store {
  ready = false;
  seq: number | null = null;
  conn: Connection = "starting";
  topics = new Map<string, Topic>();
  conversations = new Map<string, Conversation>();
  reminders = new Map<string, Reminder>();
  schedules = new Map<string, Schedule>();
  pins: Pin[] = [];
  pinsSeq = 0;
  settings: Settings | null = null;
  server: Server | null = null;
  /** Cached model catalog from `GET /models`, persisted in IndexedDB `meta` across reloads. */
  models: ModelOption[] = [];
  /** Epoch ms when `models` was last refreshed from the server (0 if never). */
  modelsAt = 0;
  /** The subscription's usage (2.10), from the newest `usage` frame; not stored on the device. */
  usage: UsageFrame | null = null;
  /** Messages of the conversations opened in this session, sorted by `order`. */
  messages = new Map<string, Message[]>();
  earlier = new Map<string, Earlier>();
  outbox: Outgoing[] = [];
  drafts = new Map<string, string>();
  /** Read marks to send: conversation id to the message read through. */
  reads = new Map<string, string>();
  live = new Map<string, LiveTurn>();
  /** client_id of a sent first message (or a routed one) to the conversation it went to. */
  created = new Map<string, string>();
  /** Routed sends of this session, by the conversation they went to: the "sent to" line. */
  routed = new Map<string, RoutedNote>();
  /** How far the server's clock is ahead of this one, in seconds, from the `now` of `/sync` and `hello`. */
  skew = 0;
  /** Bumped by every change, the client's own state included: the screens redraw when it moves. */
  version = 0;
  /**
   * Bumped only when what the lists derive from changes (topics, conversations, messages, reminders, schedules,
   * pins, settings, the server, the outbox, `earlier`), never for the connection, usage or a running turn's
   * live activity and text: the tree and the rows of each pane are rebuilt only when it moves (`App.memo`).
   */
  dataVersion = 0;

  persistence: Persistence;
  private listeners = new Set<() => void>();
  private scheduled = false;
  private liveListeners = new Map<string, Set<() => void>>();
  private liveScheduled = new Set<string>();
  private messageOwner = new Map<string, string>();
  now: () => number;

  constructor(persistence: Persistence = new NoPersistence(), now: () => number = () => Date.now() / 1000) {
    this.persistence = persistence;
    this.now = now;
  }

  // ------------------------------------------------------------ listening

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /**
   * Listens to one conversation's live reply as it grows. A reply delta that only adds to text already
   * shown tells these listeners and nobody else, so the rest of the app is not redrawn for each one.
   */
  subscribeLive(conversationId: string, listener: () => void): () => void {
    let set = this.liveListeners.get(conversationId);
    if (!set) this.liveListeners.set(conversationId, (set = new Set()));
    set.add(listener);
    return () => {
      set.delete(listener);
      if (!set.size && this.liveListeners.get(conversationId) === set) this.liveListeners.delete(conversationId);
    };
  }

  /** The data the lists derive from changed: tells listeners once, after the current burst of changes. */
  changed(): void {
    this.dataVersion++;
    this.notify();
  }

  /** Something only the screens show changed (no list derives from it): they redraw, the lists stay. */
  notify(): void {
    this.version++;
    if (this.scheduled) return;
    this.scheduled = true;
    queueMicrotask(() => {
      this.scheduled = false;
      for (const l of [...this.listeners]) l();
    });
  }

  private liveGrew(conversationId: string): void {
    if (!this.liveListeners.has(conversationId) || this.liveScheduled.has(conversationId)) return;
    this.liveScheduled.add(conversationId);
    queueMicrotask(() => {
      this.liveScheduled.delete(conversationId);
      for (const l of [...(this.liveListeners.get(conversationId) ?? [])]) l();
    });
  }

  setConnection(conn: Connection): void {
    if (this.conn === conn) return;
    this.conn = conn;
    this.notify();
  }

  // ------------------------------------------------------------ loading

  /** The local copy, read at start: the app draws from it before the network answers. */
  hydrate(s: Snapshot): void {
    this.seq = s.seq;
    for (const t of s.topics) this.topics.set(t.id, t);
    for (const c of s.conversations) this.conversations.set(c.id, c);
    for (const r of s.reminders) this.reminders.set(r.id, r);
    for (const sc of s.schedules) this.schedules.set(sc.id, sc);
    if (s.pins) {
      this.pins = s.pins.items;
      this.pinsSeq = s.pins.seq;
    }
    this.settings = s.settings;
    this.server = s.server;
    this.models = applyPinnedModels(s.models ?? [], s.settings?.pinned_models);
    this.modelsAt = s.modelsAt ?? 0;
    this.outbox = s.outbox;
    for (const d of s.drafts) this.drafts.set(d.id, d.text);
    this.reads = new Map(Object.entries(s.reads));
    this.ready = s.seq !== null;
    this.changed();
  }

  /** The bootstrap. It replaces everything the server owns; the outbox and drafts stay. */
  bootstrap(sync: SyncResponse): void {
    const p = this.persistence;
    p.clearServerData();
    this.topics.clear();
    this.conversations.clear();
    this.reminders.clear();
    this.schedules.clear();
    this.messages.clear();
    this.messageOwner.clear();
    this.earlier.clear();
    this.live.clear();
    for (const t of sync.topics) this.topics.set(t.id, t);
    for (const c of sync.conversations) this.conversations.set(c.id, c);
    for (const r of sync.reminders) this.reminders.set(r.id, r);
    for (const s of sync.schedules) this.schedules.set(s.id, s);
    this.pins = sync.pins.items;
    this.pinsSeq = sync.pins.seq;
    this.settings = sync.settings;
    this.server = sync.server;
    if (this.models.length) {
      this.models = applyPinnedModels(this.models, sync.settings.pinned_models);
      p.setMeta("models", this.models);
    }
    p.put("topics", sync.topics);
    p.put("conversations", sync.conversations);
    p.put("reminders", sync.reminders);
    p.put("schedules", sync.schedules);
    p.setMeta("pins", sync.pins);
    p.setMeta("settings", sync.settings);
    p.setMeta("server", sync.server);
    p.setMeta("reads", Object.fromEntries(this.reads));
    this.setClock(sync.now);
    this.setSeq(sync.seq);
    this.ready = true;
    this.changed();
  }

  setSeq(seq: number): void {
    if (this.seq !== null && seq <= this.seq) return;
    this.seq = seq;
    this.persistence.setMeta("seq", seq);
  }

  setUsage(usage: UsageFrame): void {
    this.usage = usage;
    this.notify();
  }

  setServer(server: Server): void {
    this.server = server;
    this.persistence.setMeta("server", server);
    this.changed();
  }

  /** Stores a freshly fetched model catalog in memory and IndexedDB. */
  setModels(models: ModelOption[], at: number): void {
    this.models = applyPinnedModels(models, this.settings?.pinned_models);
    this.modelsAt = at;
    this.persistence.setMeta("models", this.models);
    this.persistence.setMeta("models_at", at);
    this.notify();
  }

  /** The server's clock as it answered (`now`): how far it is from this one. */
  setClock(serverNow: number): void {
    if (!Number.isFinite(serverNow)) return;
    this.skew = serverNow - this.now();
  }

  /** Now, on the server's clock as far as this client can tell. */
  serverNow(): number {
    return this.now() + this.skew;
  }

  // ------------------------------------------------------------ the feed

  applyFeed(item: FeedItem): void {
    switch (item.type) {
      case "topic": this.applyTopic(item.topic); break;
      case "conversation": this.applyConversation(item.conversation); break;
      case "message": this.applyMessage(item.message); break;
      case "reminder": this.applyReminder(item.reminder); break;
      case "schedule": this.applySchedule(item.schedule); break;
      case "pins":
        if (item.pins.seq >= this.pinsSeq) {
          this.pins = item.pins.items;
          this.pinsSeq = item.pins.seq;
          this.persistence.setMeta("pins", item.pins);
        }
        break;
      case "settings": this.applySettings(item.settings); break;
      case "deleted": this.applyDeleted(item.kind, item.id); break;
      case "_unknown":
        // A newer server's item type: ignored, but the cursor moves past it.
        if (item.seq !== null) this.setSeq(item.seq);
        return;
    }
    this.changed();
  }

  /** What a pin change answers: the list, and every topic and conversation whose `pinned` flipped. */
  applyPins(change: PinsChange): void {
    this.applyFeed({ type: "pins", seq: change.pins.seq, pins: change.pins });
    for (const t of change.topics) this.applyTopic(t);
    for (const c of change.conversations) this.applyConversation(c);
  }

  /** Instance settings from the feed or a `PATCH /settings` answer, unless older than what is here. */
  applySettings(settings: Settings): void {
    if (this.settings && settings.seq < this.settings.seq) return;
    this.settings = settings;
    this.persistence.setMeta("settings", settings);
    if (this.models.length) {
      this.models = applyPinnedModels(this.models, settings.pinned_models);
      this.persistence.setMeta("models", this.models);
    }
    this.changed();
  }

  applyTopic(t: Topic): void {
    const have = this.topics.get(t.id);
    if (have && have.seq > t.seq) return;
    this.topics.set(t.id, t);
    this.persistence.put("topics", [t]);
    this.changed();
  }

  applyConversation(c: Conversation): void {
    const have = this.conversations.get(c.id);
    if (have && have.seq > c.seq) return;
    this.conversations.set(c.id, c);
    this.persistence.put("conversations", [c]);
    const turn = this.live.get(c.id);
    if (turn && c.run === "idle" && turn.text && !turn.ended) {
      turn.ended = true; // the stored reply is on its way
      turn.ended_at = this.now();
    }
    else if (turn && (turn.ended ? c.run !== "idle" : c.run === "idle" || turn.turn_id !== c.turn_id)) this.live.delete(c.id);
    const sent = this.reads.get(c.id);
    if (sent && c.read_through === sent) this.dropRead(c.id);
    this.changed();
  }

  applyMessage(m: Message): void {
    this.messageOwner.set(m.id, m.conversation_id);
    this.persistence.put("messages", [m]);
    if (m.client_id) this.settleOutgoing(m.client_id, m.conversation_id);
    const list = this.messages.get(m.conversation_id);
    if (list) {
      const i = list.findIndex((x) => x.id === m.id);
      if (i >= 0) {
        if (list[i].seq > m.seq) return;
        list[i] = m;
      } else {
        let at = list.length;
        while (at > 0 && list[at - 1].order > m.order) at--;
        list.splice(at, 0, m);
      }
      this.messages.set(m.conversation_id, [...list]);
    }
    // The stored reply replaces the provisional text.
    const turn = this.live.get(m.conversation_id);
    if (turn && m.turn_id === turn.turn_id && (m.role === "agent" || m.kind === "failure")) {
      if (turn.ended) this.live.delete(m.conversation_id);
      else turn.text = "";
    }
    this.changed();
  }

  applyReminder(r: Reminder): void {
    const have = this.reminders.get(r.id);
    if (have && have.seq > r.seq) return;
    this.reminders.set(r.id, r);
    this.persistence.put("reminders", [r]);
    this.changed();
  }

  applySchedule(s: Schedule): void {
    const have = this.schedules.get(s.id);
    if (have && have.seq > s.seq) return;
    this.schedules.set(s.id, s);
    this.persistence.put("schedules", [s]);
    this.changed();
  }

  private applyDeleted(kind: string, id: string): void {
    const p = this.persistence;
    if (kind === "topic") {
      this.topics.delete(id);
      p.remove("topics", [id]);
    } else if (kind === "conversation") {
      this.conversations.delete(id);
      this.messages.delete(id);
      for (const [message, owner] of this.messageOwner) if (owner === id) this.messageOwner.delete(message);
      this.earlier.delete(id);
      this.live.delete(id);
      p.remove("conversations", [id]);
      p.removeMessagesOf(id);
    } else if (kind === "message") {
      const owner = this.messageOwner.get(id);
      const list = owner ? this.messages.get(owner) : undefined;
      if (owner && list) this.messages.set(owner, list.filter((m) => m.id !== id));
      this.messageOwner.delete(id);
      p.remove("messages", [id]);
    } else if (kind === "reminder") {
      this.reminders.delete(id);
      p.remove("reminders", [id]);
    } else if (kind === "schedule") {
      this.schedules.delete(id);
      p.remove("schedules", [id]);
    }
  }

  // ------------------------------------------------------------ live turns

  applyActivity(f: ActivityFrame): void {
    let turn = this.live.get(f.conversation_id);
    if (!turn || turn.turn_id !== f.turn_id) {
      turn = { turn_id: f.turn_id, items: [], running: [], text: "", seen_at: this.serverNow() };
      this.live.set(f.conversation_id, turn);
    }
    if (f.reset) turn.items = [...f.items];
    else {
      const known = new Set(turn.items.map((i) => i.id));
      turn.items = [...turn.items, ...f.items.filter((i) => !known.has(i.id))];
    }
    turn.running = f.running ?? [];
    // 2.7: steps arrive before the text written after them, so the text held now was narration (an item has it).
    if (f.items.length) turn.text = "";
    this.notify();
  }

  applyTurnStatus(f: TurnStatusFrame): void {
    let turn = this.live.get(f.conversation_id);
    if (!turn || turn.turn_id !== f.turn_id) {
      if (f.status === null) return;
      turn = { turn_id: f.turn_id, items: [], running: [], text: "", seen_at: this.serverNow() };
      this.live.set(f.conversation_id, turn);
    }
    turn.status = f.status === null ? null : { text: f.status, phase: f.phase ?? null, progress: f.progress ?? null };
    this.notify();
  }

  applyReplyDelta(f: ReplyDeltaFrame): void {
    let turn = this.live.get(f.conversation_id);
    if (!turn || turn.turn_id !== f.turn_id) {
      turn = { turn_id: f.turn_id, items: [], running: [], text: "", seen_at: this.serverNow() };
      this.live.set(f.conversation_id, turn);
    }
    const growing = turn.text !== "";
    turn.text += f.text;
    // More of a reply already shown: only its live view redraws. Its start (or a new turn) changes what the pane shows.
    if (growing) this.liveGrew(f.conversation_id);
    else this.notify();
  }

  /** The live turn to draw for a conversation, if any. */
  liveTurn(conversationId: string): LiveTurn | undefined {
    const turn = this.live.get(conversationId);
    if (turn?.ended && this.now() - (turn.ended_at ?? 0) > 15) return undefined;
    return turn;
  }

  dropLive(conversationId: string): void {
    if (this.live.delete(conversationId)) this.notify();
  }

  // ------------------------------------------------------------ messages of a conversation

  /** Puts a page of messages (from the local copy or the server) with those already held. */
  mergeMessages(conversationId: string, page: Message[], persist: boolean): void {
    const byId = new Map<string, Message>();
    for (const m of this.messages.get(conversationId) ?? []) byId.set(m.id, m);
    for (const m of page) {
      const have = byId.get(m.id);
      if (!have || have.seq <= m.seq) byId.set(m.id, m);
      this.messageOwner.set(m.id, conversationId);
      if (m.client_id) this.settleOutgoing(m.client_id, conversationId);
    }
    this.messages.set(conversationId, [...byId.values()].sort((a, b) => a.order - b.order));
    if (persist) this.persistence.put("messages", page);
    this.changed();
  }

  setEarlier(conversationId: string, earlier: Earlier): void {
    this.earlier.set(conversationId, earlier);
    this.changed();
  }

  // ------------------------------------------------------------ the outbox

  enqueue(out: Outgoing): void {
    this.outbox = [...this.outbox, out];
    this.persistence.put("outbox", [out]);
    this.changed();
  }

  updateOutgoing(clientId: string, patch: Partial<Outgoing>): void {
    this.outbox = this.outbox.map((o) => (o.client_id === clientId ? { ...o, ...patch } : o));
    const now = this.outbox.find((o) => o.client_id === clientId);
    if (now) this.persistence.put("outbox", [now]);
    this.changed();
  }

  removeOutgoing(clientId: string): void {
    if (!this.outbox.some((o) => o.client_id === clientId)) return;
    this.outbox = this.outbox.filter((o) => o.client_id !== clientId);
    this.persistence.remove("outbox", [clientId]);
    this.changed();
  }

  /**
   * The stored message for a send arrived (by the response or the feed, whichever is first). A
   * routed send stays queued until its answer, which alone says where it went and why; the
   * retry of a lost answer returns the stored decision.
   */
  private settleOutgoing(clientId: string, conversationId: string): void {
    const out = this.outbox.find((o) => o.client_id === clientId);
    if (!out) return;
    if (out.kind !== "message") this.created.set(clientId, conversationId);
    if (out.kind === "route") {
      if (out.stored_in !== conversationId) this.updateOutgoing(clientId, { stored_in: conversationId });
      return;
    }
    this.removeOutgoing(clientId);
  }

  /** The answer to a routed send: where it went. */
  noteRouted(clientId: string, routed: Routed): void {
    this.created.set(clientId, routed.conversation_id);
    this.routed.set(routed.conversation_id, { routed, client_id: clientId, at: this.serverNow() });
    this.removeOutgoing(clientId);
  }

  /** Sends not yet stored for a conversation (or, for a new one, under `new:<client_id>`). */
  outgoingFor(conversationId: string): Outgoing[] {
    return this.outbox.filter((o) => !o.stored_in && (o.conversation_id === conversationId || `new:${o.client_id}` === conversationId));
  }

  // ------------------------------------------------------------ drafts and read marks

  setDraft(id: string, text: string): void {
    if ((this.drafts.get(id) ?? "") === text) return;
    if (text) {
      this.drafts.set(id, text);
      this.persistence.put("drafts", [{ id, text }]);
    } else {
      this.drafts.delete(id);
      this.persistence.remove("drafts", [id]);
    }
  }

  wantRead(conversationId: string, through: string): void {
    if (this.reads.get(conversationId) === through) return;
    this.reads.set(conversationId, through);
    this.persistence.setMeta("reads", Object.fromEntries(this.reads));
  }

  dropRead(conversationId: string): void {
    if (!this.reads.delete(conversationId)) return;
    this.persistence.setMeta("reads", Object.fromEntries(this.reads));
  }
}
