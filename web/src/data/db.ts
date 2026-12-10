// The local copy, in IndexedDB: what makes the app open at once and read offline. One object
// store per resource, a `meta` store for the cursor and the singletons, and the outbox and drafts.
import type { Attachment, Conversation, Message, ModelOption, Pins, Reminder, Schedule, Server, Settings, Topic } from "@protocol";

export interface Outgoing {
  client_id: string;
  /** message: in a conversation; conversation: the first of a new one in a topic; route: Ask, the server picks where. */
  kind: "message" | "conversation" | "route";
  /** The conversation it is sent in; null for one that starts a conversation or is routed. */
  conversation_id: string | null;
  /** The topic a new conversation goes in; null for a message or a routed one. */
  topic_id: string | null;
  text: string;
  /** Files uploaded already (`POST /uploads`), sent by id with the text. Absent on sends from before 2026-11-29. */
  attachments?: Attachment[];
  created_at: number;
  /** pending: waiting for a 2xx; failed: the server refused it (4xx), kept until retried or discarded. */
  state: "pending" | "failed";
  error: string | null;
  /** A new conversation's starting directory on the server, when it names its own (protocol 2.3). */
  start_dir?: string;
  /** A new conversation's own model, when it names one (protocol 2.21). */
  model_override?: string;
  /** A new conversation's own effort level, when it names one (protocol 2.23). */
  effort_override?: string;
  /** A routed send whose stored message came by the feed first: the conversation it is in. It stays queued until the answer says where it went. */
  stored_in?: string | null;
}

export interface Snapshot {
  seq: number | null;
  topics: Topic[];
  conversations: Conversation[];
  reminders: Reminder[];
  schedules: Schedule[];
  pins: Pins | null;
  settings: Settings | null;
  server: Server | null;
  outbox: Outgoing[];
  drafts: { id: string; text: string }[];
  reads: Record<string, string>;
  models?: ModelOption[];
  modelsAt?: number;
}

export type Table = "topics" | "conversations" | "messages" | "reminders" | "schedules" | "outbox" | "drafts";
const TABLES: Record<Table, string> = {
  topics: "id", conversations: "id", messages: "id", reminders: "id", schedules: "id", outbox: "client_id", drafts: "id",
};

/** What the store needs from the local copy. All writes are fire-and-forget; `idle` waits for them. */
export interface Persistence {
  load(): Promise<Snapshot>;
  put(table: Table, values: unknown[]): void;
  remove(table: Table, keys: string[]): void;
  setMeta(key: string, value: unknown): void;
  messages(conversationId: string): Promise<Message[]>;
  removeMessagesOf(conversationId: string): void;
  /** Drops everything the server owns (not the outbox or the drafts): a resync. */
  clearServerData(): void;
  idle(): Promise<void>;
}

function req<T>(r: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

export class Db implements Persistence {
  private db: Promise<IDBDatabase>;
  private pending: Promise<unknown> = Promise.resolve();
  private open: IDBDatabase | null = null;

  constructor(name = "claub", factory: IDBFactory = indexedDB) {
    this.db = new Promise((resolve, reject) => {
      const open = factory.open(name, 1);
      open.onupgradeneeded = () => {
        const db = open.result;
        for (const [table, key] of Object.entries(TABLES)) {
          const store = db.createObjectStore(table, { keyPath: key });
          if (table === "messages") store.createIndex("conversation_id", "conversation_id");
        }
        db.createObjectStore("meta");
      };
      open.onsuccess = () => {
        this.open = open.result;
        resolve(open.result);
      };
      open.onerror = () => reject(open.error);
    });
  }

  /** The writes of the current burst, in order, and the tables they touch: one transaction at the end of it. */
  private batch: { tables: Set<string>; work: ((tx: IDBTransaction) => void)[] } | null = null;

  /**
   * A write. The writes of one burst (a catch-up page applies up to a thousand items at once) go into
   * one transaction, started at the end of the current task (a microtask), in the order they were
   * asked for; IndexedDB keeps overlapping transactions in the order they were started, so a send typed
   * just before the tab closes is still stored.
   */
  private write(tables: string[], work: (tx: IDBTransaction) => void): void {
    if (!this.batch) {
      this.batch = { tables: new Set(), work: [] };
      queueMicrotask(() => this.commit());
    }
    for (const t of tables) this.batch.tables.add(t);
    this.batch.work.push(work);
  }

  /** Starts the batched writes now, as one transaction. */
  private commit(): void {
    const batch = this.batch;
    if (!batch) return;
    this.batch = null;
    const run = (db: IDBDatabase) => new Promise<void>((resolve, reject) => {
      const tx = db.transaction([...batch.tables], "readwrite");
      tx.oncomplete = () => resolve();
      tx.onerror = tx.onabort = () => reject(tx.error);
      for (const work of batch.work) {
        try {
          work(tx);
        } catch (e) {
          console.warn("claub: a local write failed", e); // the others in the batch still go
        }
      }
      tx.commit?.();
    });
    const done = (this.open ? run(this.open) : this.db.then(run)).catch((e) => console.warn("claub: local write failed", e));
    this.pending = Promise.all([this.pending, done]);
  }

  async load(): Promise<Snapshot> {
    const tx = (await this.db).transaction(["topics", "conversations", "reminders", "schedules", "outbox", "drafts", "meta"]);
    const all = <T>(table: string) => req(tx.objectStore(table).getAll() as IDBRequest<T[]>);
    const meta = <T>(key: string) => req(tx.objectStore("meta").get(key) as IDBRequest<T | undefined>);
    const [topics, conversations, reminders, schedules, outbox, drafts, seq, pins, settings, server, reads, models, modelsAt] = await Promise.all([
      all<Topic>("topics"), all<Conversation>("conversations"), all<Reminder>("reminders"), all<Schedule>("schedules"),
      all<Outgoing>("outbox"), all<{ id: string; text: string }>("drafts"),
      meta<number>("seq"), meta<Pins>("pins"), meta<Settings>("settings"), meta<Server>("server"),
      meta<Record<string, string>>("reads"), meta<ModelOption[]>("models"), meta<number>("models_at"),
    ]);
    outbox.sort((a, b) => a.created_at - b.created_at);
    return {
      seq: seq ?? null, topics, conversations, reminders, schedules, pins: pins ?? null, settings: settings ?? null,
      server: server ?? null, outbox, drafts, reads: reads ?? {},
      models: Array.isArray(models) ? models : [], modelsAt: typeof modelsAt === "number" ? modelsAt : 0,
    };
  }

  put(table: Table, values: unknown[]): void {
    if (values.length) this.write([table], (tx) => values.forEach((v) => tx.objectStore(table).put(v)));
  }

  remove(table: Table, keys: string[]): void {
    if (keys.length) this.write([table], (tx) => keys.forEach((k) => tx.objectStore(table).delete(k)));
  }

  setMeta(key: string, value: unknown): void {
    this.write(["meta"], (tx) => tx.objectStore("meta").put(value, key));
  }

  async messages(conversationId: string): Promise<Message[]> {
    this.commit();
    await this.pending;
    const tx = (await this.db).transaction(["messages"]);
    const found = await req(tx.objectStore("messages").index("conversation_id").getAll(conversationId) as IDBRequest<Message[]>);
    return found.sort((a, b) => a.order - b.order);
  }

  removeMessagesOf(conversationId: string): void {
    this.write(["messages"], (tx) => {
      const cursor = tx.objectStore("messages").index("conversation_id").openKeyCursor(conversationId);
      cursor.onsuccess = () => {
        const c = cursor.result;
        if (!c) return;
        tx.objectStore("messages").delete(c.primaryKey);
        c.continue();
      };
    });
  }

  clearServerData(): void {
    const tables = ["topics", "conversations", "messages", "reminders", "schedules"];
    this.write([...tables, "meta"], (tx) => {
      tables.forEach((t) => tx.objectStore(t).clear());
      for (const key of ["seq", "pins", "settings", "server", "reads"]) tx.objectStore("meta").delete(key);
    });
  }

  idle(): Promise<void> {
    this.commit();
    return this.pending.then(() => undefined);
  }
}

/** No local copy: for tests of the store alone, and for a browser that refuses IndexedDB. */
export class NoPersistence implements Persistence {
  async load(): Promise<Snapshot> {
    return { seq: null, topics: [], conversations: [], reminders: [], schedules: [], pins: null, settings: null, server: null, outbox: [], drafts: [], reads: {}, models: [], modelsAt: 0 };
  }
  put(): void {}
  remove(): void {}
  setMeta(): void {}
  async messages(): Promise<Message[]> {
    return [];
  }
  removeMessagesOf(): void {}
  clearServerData(): void {}
  async idle(): Promise<void> {}
}
