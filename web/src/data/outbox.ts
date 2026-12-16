// Persistent send outbox and read-mark queue: repeats pending sends with their client id until the
// server accepts (2xx) or refuses (4xx) them, and flushes queued read marks when online.
import type { Attachment, Message } from "@protocol";
import { Api, ApiError, NetworkError, uuid } from "./api.ts";
import type { Outgoing } from "./db.ts";
import type { Store } from "./store.ts";
import { backoffDelay } from "./sync.ts";

export interface OutboxOptions {
  /** Seconds before the n-th retry (0-based). */
  backoff?: (attempt: number) => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

export class Outbox {
  store: Store;
  api: Api;
  private opts: Required<OutboxOptions>;
  private stopped = false;
  private flushing = false;
  private outboxTimer: unknown = null;
  private outboxAttempt = 0;

  constructor(store: Store, api: Api, opts: OutboxOptions = {}) {
    this.store = store;
    this.api = api;
    this.opts = {
      backoff: opts.backoff ?? ((n) => backoffDelay(n)),
      setTimer: opts.setTimer ?? ((fn, ms) => setTimeout(fn, ms)),
      clearTimer: opts.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>)),
    };
  }

  stop(): void {
    this.stopped = true;
    this.opts.clearTimer(this.outboxTimer);
  }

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
}

/** The upload ids a send names. */
function ids(out: Outgoing): string[] {
  return (out.attachments ?? []).map((a) => a.id);
}
