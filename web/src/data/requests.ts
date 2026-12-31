// On-demand REST queries and resource operations the screens perform against Claub.
import type {
  AnswerSecretRequest,
  BackgroundView, Conversation, LogEntry, ModelOption, PatchConversationRequest, PatchSettingsRequest, Pin, PinKind, ReminderAction,
  SecretRequest, SubagentTranscript, Topic, TopicSettings,
} from "@protocol";
import { Api, ApiError, NetworkError, uuid, type TextAnswer } from "./api.ts";
import type { ClaubLink } from "../model/links.ts";
import { sealSecret } from "../model/sealing.ts";
import type { Store } from "./store.ts";

const PAGE = 50;

export class Requests {
  store: Store;
  api: Api;
  private opening = new Map<string, Promise<void>>();

  constructor(store: Store, api: Api) {
    this.store = store;
    this.api = api;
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

  /** Material Design icons matching *q* (2.44), best first, for a topic's icon picker. */
  async icons(q: string) {
    return (await this.api.get("/icons", "IconsResponse", { q, limit: 48 })).icons;
  }

  /** The title of what a link to Claub opens, null when there is no such thing (or, a page's, the server is before 2.46). */
  async linkTitle({ kind, id }: ClaubLink): Promise<string | null> {
    try {
      if (kind === "page") return (await this.api.get(`/pages/${id}`, "PageInfo")).title;
      if (kind === "conversation") return (await this.api.get(`/conversations/${id}`, "Conversation")).title;
      return (await this.api.get(`/topics/${id}`, "Topic")).title;
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null;
      throw e;
    }
  }

  async search(q: string, conversationId?: string) {
    return (await this.api.get("/search", "SearchResponse", { q, conversation: conversationId, kinds: "message", limit: 50 })).hits;
  }

  // ------------------------------------------------------------ operations

  /** Send now (2.37): interrupt the running turn so the messages waiting for it are answered at once. Its live turn
   * stays: with Claude the same turn goes on to answer them. */
  async sendNow(conversationId: string): Promise<boolean> {
    return (await this.api.post(`/conversations/${conversationId}/send-now`, "InterruptResponse")).interrupted;
  }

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
   * in this one request, encrypted here (`sealSecret`), and nowhere else: not the outbox, the drafts or the
   * local copy.
   */
  async answerSecret(request: SecretRequest, value: string | null): Promise<SecretRequest> {
    const body: AnswerSecretRequest = value === null ? { value: null } : { value: null, sealed: await sealSecret(request, value) };
    return (await this.api.post(`/secrets/${encodeURIComponent(request.id)}`, "AnswerSecretResponse", body)).secret;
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

  /** `GET /conversations/{id}/background/{task}` (2.51): what a running background task has done so far. */
  async backgroundView(conversationId: string, taskId: string): Promise<BackgroundView> {
    return this.api.get(`/conversations/${encodeURIComponent(conversationId)}/background/${encodeURIComponent(taskId)}`, "BackgroundView");
  }

  /** `GET /conversations/{id}/subagents/{subagent}` (2.35): a subagent's card and transcript, read-only. */
  async subagent(conversationId: string, subagentId: string): Promise<SubagentTranscript> {
    return this.api.get(`/conversations/${encodeURIComponent(conversationId)}/subagents/${encodeURIComponent(subagentId)}`, "SubagentTranscript");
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
