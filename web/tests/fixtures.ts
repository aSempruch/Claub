import type { Conversation, Message, Topic, SyncResponse, Reminder } from "@protocol";

let seq = 100;
export const nextSeq = () => ++seq;

export function topic(id: string, parent: string | null, extra: Partial<Topic> & { color?: string; own?: boolean } = {}): Topic {
  const { color, own, ...rest } = extra;
  return {
    id, parent_id: parent, root: parent === null, title: id, position: 0, state: "open", locked: false, pinned: false, avatar_url: null,
    settings: color && own !== false ? { color } : {}, resolved: color ? { color: { value: color, from: id } } : {},
    grantable: [], created_at: 1000, updated_at: 1000, closed_at: null, seq: nextSeq(), ...rest,
  };
}

export function conversation(id: string, topicId: string, extra: Partial<Conversation> = {}): Conversation {
  return {
    id, topic_id: topicId, topic_path: [], title: id, title_provisional: false, origin: "chat", run: "idle", turn_id: null, run_started_at: null,
    attention: "none", attention_reasons: [], pending: null, bucket: "idle", live: true, closed: false, trashed_at: null, pinned: false, unread: 0,
    read_through: null, last_message: null, last_activity_at: 1000, model_override: null, voice_model_override: null, context_pct: null, links: {},
    created_at: 1000, seq: nextSeq(), ...extra,
  };
}

export function message(id: string, conversationId: string, order: number, extra: Partial<Message> = {}): Message {
  return {
    id, order, conversation_id: conversationId, turn_id: null, role: "agent", kind: "text", text: id, activity: null,
    attachments: [], reminder_id: null, client_id: null, steered: false, source: "web", at: 1000 + order, seq: nextSeq(), ...extra,
  };
}

export function reminder(id: string, conversationId: string, extra: Partial<Reminder> = {}): Reminder {
  return {
    id, topic_id: "t", conversation_id: conversationId, text: id, reminder: true, step: "nag", top_step: "nag", state: "open",
    snoozed_until: null, next_escalation_at: null, created_at: 1000, updated_at: 1000, outcomes: [], seq: nextSeq(), ...extra,
  };
}

export function syncResponse(extra: Partial<SyncResponse> = {}): SyncResponse {
  return {
    seq: 50, now: 1000, topics: [topic("root", null), topic("main", "root")], conversations: [conversation("c1", "main", { seq: 40 })],
    reminders: [], schedules: [], pins: { items: [], seq: 1 },
    settings: { quiet_hours: null, escalation: { bubble_to_nag_s: 1, nag_to_call_s: 1, nag_repeat_s: 1, snooze_s: 1, ring_s: 1 }, default_ceiling: "nag", seq: 1 },
    call: null,
    server: { protocol: { major: 2, minor: 0 }, instance: "test", capabilities: [], push: { fcm: "none", webpush: "none" }, limits: { upload_bytes: 1, message_files: 1, message_bytes: 1 } },
    ...extra,
  };
}
