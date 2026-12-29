// The app's own state (which pane has the keys, where each pane's cursor is, what is open, what
// is folded) and every action, by the ids of `keys/keymap.ts`. The components draw this and call
// `act`; the key engine calls `act` too, so the mouse and the keyboard do the same things.
import type { Attachment, Conversation, Message, ModelOption, PathSegment, PinKind, Topic } from "@protocol";
import { VOICE_EFFORT, headerModel, modelProvider } from "../model/modelinfo.ts";
import { LinkTitles } from "../model/links.ts";
import { replyToStartAt, type Opening } from "../model/opening.ts";
import { startsRun } from "../model/runs.ts";
import { heldMessages, inlineSteers } from "../model/steps.ts";
import { BrowserCallAudio } from "../call/audio.ts";
import { CallManager, refusal } from "../call/manager.ts";
import { Api, ApiError, NetworkError } from "../data/api.ts";
import { Db, NoPersistence, type Outgoing, type Persistence } from "../data/db.ts";
import { Outbox } from "../data/outbox.ts";
import { Requests } from "../data/requests.ts";
import { Store } from "../data/store.ts";
import { Sync } from "../data/sync.ts";
import { Attaching } from "../model/attaching.ts";
import { Dictations, screenWakeLock, targetKey, typedBack, type DictationRef, type DictationsEnv, type DictationTarget } from "../dictate/dictations.ts";
import { KeyEngine, type KeyState } from "../keys/engine.ts";
import { bindings } from "../keys/keymap.ts";
import { EMPTY, flashSearch, flashStep, type FlashState, type Labelled } from "../keys/flash.ts";
import { cursorPoint, readScreen, type FlashScreen } from "./flash.ts";
import {
  OLDER_STEP, RECENT_STEP, Tree, focusable, homeRows, isFolded, needsYou, openReminder, rowConversationId, rowTopicId, running, topicRows, treeConversations,
  type Mode, type Row,
} from "../model/tree.ts";

/**
 * The panes: Home (the one sidebar: topics, their conversations and the buttons that start new ones)
 * and, beside it, the conversation or, when asked for, a topic's details (schedules, older, trash).
 */
export type Pane = "home" | "topic" | "conv";

/** How far `j` and `k` scroll the conversation, in pixels (about three lines of text). */
export const LINE_STEP = 64;
/** The share of what is left of a glide that each frame covers: fast at first, settling softly. */
const GLIDE_EASE = 0.22;
/** Holding `j` or `k`: the conversation scrolls at this speed (pixels a second) until the key is let go. */
export const HOLD_SPEED = 900;
/** The hold reaches full speed over this long (ms), so a tap does not lurch. */
const HOLD_RAMP = 120;

export interface Place {
  topicId: string | null;
  convId: string | null;
  pane: Pane;
}

export type PickerMode =
  | "topics" | "live" | "conversations" | "said" | "here" | "recent" | "help" | "pane-keys" | "pins"
  | "move-conversation" | "move-topic" | "color" | "notify";

export type Overlay =
  | { kind: "picker"; mode: PickerMode; subject?: string }
  | { kind: "prompt"; title: string; value: string; placeholder: string; action: string; multiline?: boolean; submit: (text: string) => void;
      /** The dictation box this prompt offers the mic for (Ask: `ask`). */ dictate?: string;
      /** Show clickable model choices from `GET /models` above the input. */ pickModel?: boolean;
      /** Show clickable effort-level choices above the input. */ pickEffort?: boolean;
      /** Optional button that submits `"-"` to clear an override back to inherited. */ clearLabel?: string }
  | { kind: "topic-settings"; topicId: string }
  /** A conversation's model and effort pills together (the header's model, or its menu). */
  | { kind: "model-effort"; convId: string }
  /** The model calls run on (the conversation menu's "Voice model"), or, with `call` (the call button held), the
   *  model to call on now: picking one starts the call. */
  | { kind: "voice-model"; target: { conversationId: string } | { topicId: string }; call: boolean }
  | { kind: "topic-log"; topicId: string }
  | { kind: "instructions"; topicId: string }
  | { kind: "settings" }
  /** The sends the server refused, wherever they were written (the status bar's "not sent"). */
  | { kind: "not-sent" }
  /** An attachment's picture, large over the page. */
  | { kind: "image"; name: string; url: string }
  /** A subagent's transcript (2.35), read-only: its card in [convId] or its background task there. */
  | { kind: "subagent"; convId: string; subagentId: string }
  | { kind: "menu"; x: number; y: number; items: { label: string; action: string; danger?: boolean }[]; context: Partial<Context> };

/** What an action acts on, when it is not what the cursor says (a menu opened on a row). */
export interface Context {
  topicId: string | null;
  convId: string | null;
}

/** A row of the conversation pane. */
export type ConvRow =
  | { key: string; kind: "earlier" }
  | { key: string; kind: "message"; message: Message; /** The turn's tool activity, drawn under the reply it led to. */ activity?: Message;
      /** A divider goes above it: the agent's message after its own from another turn or over a minute earlier (`startsRun`). */ run?: boolean }
  | { key: string; kind: "outgoing"; out: Outgoing }
  /** Dictated words after Stop and send, waiting for the rest of Claub's transcript. */
  /** Dictated words still being transcribed, or (`typed`) a message typed meanwhile, waiting to go after them. */
  | { key: string; kind: "dictating"; text: string; typed?: boolean };

export type Theme = "system" | "dark" | "light";

interface Saved {
  folds: Record<string, boolean>;
  /** Folds of the child topics in the list pane; they start folded. */
  listFolds: Record<string, boolean>;
  showClosed: boolean;
  recents: string[];
  theme: Theme;
  numbers: boolean;
  place: Place | null;
  /** Which tab of Home is open: "agents" or a machine's name ("system", from before one tab per machine, opens the first). */
  mode: Mode;
}

function loadSaved(): Saved {
  const base: Saved = { folds: {}, listFolds: {}, showClosed: false, recents: [], theme: "system", numbers: true, place: null, mode: "agents" };
  try {
    return { ...base, ...JSON.parse(localStorage.getItem("claub.ui") ?? "{}") };
  } catch {
    return base;
  }
}

/** How long a client-cached `GET /models` catalog stays fresh without re-fetching (6 hours). */
export const MODELS_TTL_MS = 6 * 60 * 60 * 1000;
/** Retry interval when the catalog is empty (e.g., transient failure or older server). */
const MODELS_EMPTY_BACKOFF_MS = 60_000;

export class App {
  api: Api;
  store: Store;
  sync: Sync;
  outbox: Outbox;
  requests: Requests;
  /** What bare links to Claub in agent text are shown as. */
  linkTitles: LinkTitles;
  private modelsRequest: Promise<ModelOption[]> | null = null;
  private modelsCheckedAt = 0;
  private wasOnline = false;
  calls: CallManager;
  keys: KeyEngine;
  keyState: KeyState = { pending: [], count: null, menu: false };

  pane: Pane = "home";
  topicId: string | null = null;
  /** A conversation id, `draft:<topic id>` (a new one being written) or `new:<client id>` (sent, not yet stored). */
  convId: string | null = null;
  cursor: Record<Pane, string | null> = { home: null, topic: null, conv: null };
  wide = true;
  overlay: Overlay | null = null;
  /** The `s` jump while it is open: the pattern typed, the matches on screen and their labels. */
  flash: (FlashState & { screen: FlashScreen }) | null = null;
  filter: { pane: Pane; text: string; editing: boolean } | null = null;
  toast: { text: string; at: number } | null = null;
  older: Record<string, { next: string | null; more: boolean }> = {};
  /** Per topic, how many conversations the tree's "Show older" has added (while the tab lives). */
  shownOlder: Record<string, number> = {};
  /** How many conversations "Show more" under Recent has added (this tab only; a reload goes back to the newest few). */
  moreRecent = 0;
  /** What the pane beside Home shows: the conversation, or the topic details that were asked for. */
  right: "conv" | "topic" = "conv";
  private paging = new Set<string>();
  /** The same for "Trash (N)". */
  trash: Record<string, { next: string | null; more: boolean }> = {};
  /** Scroll request for the cursor row, consumed by the panes after they draw. */
  /** Where the last action asked a pane to scroll: its cursor row, or in the conversation (which has no cursor) `key`. */
  scroll: { pane: Pane; block: "nearest" | "center" | "start" | "end"; key?: string } | null = null;
  /** The conversation was scrolled to a message (a search hit, a jump): it stops following its end until Alan scrolls back down or sends. */
  convHeld = false;
  /** The open conversation as it came on screen, until the view has settled on where it starts (`startReply`). */
  opening: Opening | null = null;
  /** The reply the view was last started at, and when: opening the same conversation right after keeps it there. */
  private started: { convId: string; at: number } | null = null;
  /** Home should bring its cursor row into view when it is next drawn, though another pane has the keys. */
  scrollHome: "nearest" | "center" | null = null;
  /** Where a smooth scroll of the conversation is heading, while one runs. */
  private glideTo: number | null = null;
  private glideFrame = 0;
  /** The physical key (`KeyboardEvent.code`) of the key press being handled now, from the keydown handler. */
  pressCode: string | null = null;
  /** A held `j` or `k`: its key, its direction, where it started and its frame. */
  private hold: { code: string; dir: 1 | -1; from: number; frame: number } | null = null;
  /** A message to put the cursor on once its conversation has loaded (a search hit). */
  seek: { convId: string; messageId: string } | null = null;
  saved: Saved;
  /** The files picked in each message box, uploading or uploaded, until it is sent. */
  attaching: Attaching;
  /** The one dictation (the composer's mic), owned here so leaving its conversation never stops it. */
  dictations: Dictations;
  /** The message box should take the focus when it is next drawn. */
  wantBox = false;
  /** The conversation should scroll to its end and follow it again when it is next drawn (Alan sent a message). */
  wantBottom = false;
  /** The directory a draft conversation (`draft:<topic id>`) starts in, when it names its own. */
  startDirs = new Map<string, string>();
  /** The model a draft conversation (`draft:<topic id>`) starts on, when it names its own (protocol 2.21). */
  draftModels = new Map<string, string>();
  /** The effort level a draft conversation (`draft:<topic id>`) starts on, when it names its own (protocol 2.23). */
  draftEfforts = new Map<string, string>();
  /** On a narrow window: the pane the conversation was opened from, where Back returns. */
  convBack: Pane = "home";

  private jumps: Place[] = [];
  private jumpAt = -1;
  private lastBracket: string | null = null;
  private noAutoRead = new Set<string>();
  /** Agent messages whose full report is open under their summary (by message id), while the tab lives. */
  private openReports = new Set<string>();
  /** The derived lists, each with what it was made from (`memo`). */
  private memos = new Map<string, { deps: unknown[]; value: unknown }>();
  private toastTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(persistence?: Persistence) {
    let p = persistence;
    if (!p) {
      try {
        p = new Db();
      } catch {
        p = new NoPersistence();
      }
    }
    this.api = new Api();
    this.store = new Store(p);
    this.outbox = new Outbox(this.store, this.api);
    this.requests = new Requests(this.store, this.api);
    this.linkTitles = new LinkTitles(
      ({ kind, id }) => kind === "conversation" ? this.store.conversations.get(id)?.title : kind === "topic" ? this.store.topics.get(id)?.title : null,
      (link) => this.requests.linkTitle(link));
    this.sync = new Sync(this.store, this.api, { onOnline: () => void this.outbox.flush() });
    // An upload that ends may let a dictation waiting for it go.
    this.attaching = new Attaching((file, name) => this.api.upload(file, name), () => this.store.server?.limits ?? null, () => {
      if (this.dictations) this.dictations.flush();
      else this.redraw();
    });
    const api = this.api;
    this.calls = new CallManager({
      api: {
        start: async (body) => (await api.request("POST", "/calls", "CallResponse", { body })).body.call,
        decline: async (id) => void (await api.request("POST", `/calls/${id}/decline`, null, { body: {} })),
        current: async () => (await api.get("/calls/current", "CurrentCallResponse")).call,
      },
      audio: () => new BrowserCallAudio(),
      audioUrl: (id) => {
        const url = new URL(api.url(`/calls/${id}/audio`), location.href);
        url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
        return url.toString();
      },
    });
    this.dictations = new Dictations({
      audio: () => new BrowserCallAudio({ dictation: true }),
      url: (dictation) => {
        const url = new URL(api.url("/dictate"), location.href);
        url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
        url.searchParams.set("dictation", dictation);
        return url.toString();
      },
      ...this.dictationHooks(),
      onNote: (text) => this.say(text),
      onChange: () => this.redraw(),
      keepAwake: screenWakeLock,
    });
    this.calls.subscribe(() => this.redraw());
    this.sync.onCall = (call) => this.calls.serverCall(call);
    this.saved = loadSaved();
    this.keys = new KeyEngine(bindings(), {
      onAction: (id, count) => this.act(id, count),
      onState: (s) => {
        this.keyState = s;
        this.redraw();
      },
    });
    this.store.subscribe(() => this.settle());
  }

  // ------------------------------------------------------------ plumbing

  /** The app's own state changed: the screens redraw; the tree and the rows are rebuilt only if what they come from changed. */
  redraw(): void {
    this.store.notify();
  }

  save(): void {
    this.saved.place = { topicId: this.topicId, convId: this.convId && !this.convId.includes(":") ? this.convId : null, pane: this.pane };
    try {
      localStorage.setItem("claub.ui", JSON.stringify(this.saved));
    } catch {
      // private mode: the state lasts for this tab only
    }
  }

  say(text: string): void {
    this.toast = { text, at: Date.now() };
    if (this.toastTimer) clearTimeout(this.toastTimer);
    this.toastTimer = setTimeout(() => {
      this.toast = null;
      this.redraw();
    }, Math.max(4000, text.length * 60)); // long words need longer to read
    this.redraw();
  }

  /** Runs a request, saying what went wrong in the server's own words. */
  run(work: () => Promise<unknown>): void {
    work().catch((e) => {
      if (e instanceof NetworkError) this.say("Offline. This needs a connection.");
      else if (e instanceof ApiError) this.say(e.message);
      else {
        console.error(e);
        this.say(e instanceof Error ? e.message : String(e));
      }
    });
  }

  get tree(): Tree {
    return this.memo("tree", [], () => new Tree(this.store));
  }

  /**
   * A derived list, made again only when the store's data (`dataVersion`) or one of *deps* (compared by
   * identity: the app replaces folds and pages, never edits them in place) changed since it was made.
   * A key press, a toast or a streamed reply delta changes neither, so nothing is re-sorted for them.
   */
  private memo<T>(name: string, deps: unknown[], make: () => T): T {
    const all = [this.store.dataVersion, ...deps];
    const have = this.memos.get(name);
    if (have && have.deps.length === all.length && have.deps.every((d, i) => Object.is(d, all[i]))) return have.value as T;
    const value = make();
    this.memos.set(name, { deps: all, value });
    return value;
  }

  homeRows(): Row[] {
    // A conversation leaves a busy topic's list four hours after its last activity, without a change from the server.
    const now = this.store.serverNow();
    const minute = Math.floor(now / 60);
    const mode = this.mode();
    const deps = [minute, mode, this.saved.folds, this.saved.showClosed, this.shownOlder, this.older, this.convId, this.moreRecent];
    return this.memo("home", deps, () => homeRows(this.tree, {
      folds: this.saved.folds, showClosed: this.saved.showClosed, topLevel: this.can("top_level"), mode,
      moreRecent: this.moreRecent,
      ...this.treeConversationOptions(now),
    }));
  }

  private treeConversationOptions(now = this.store.serverNow()) {
    const moreOlder: Record<string, boolean> = {};
    for (const [id, page] of Object.entries(this.older)) moreOlder[id] = page.more;
    return { now, reveal: this.shownOlder, moreOlder, open: this.convId };
  }

  /** The tree's "Show older" under a topic: five more, paging in the topic's older conversations as they run out. */
  showOlder(topicId: string): void {
    this.shownOlder = { ...this.shownOlder, [topicId]: (this.shownOlder[topicId] ?? 0) + OLDER_STEP };
    this.redraw();
    const after = treeConversations(this.tree, topicId, this.treeConversationOptions()).older;
    if (!after || after.held >= OLDER_STEP || !after.server || this.paging.has(topicId)) return;
    this.paging.add(topicId);
    this.run(async () => {
      try {
        const next = await this.requests.olderConversations(topicId, this.older[topicId]?.next ?? null);
        this.older = { ...this.older, [topicId]: { next, more: next !== null } };
      } finally {
        this.paging.delete(topicId);
      }
      this.redraw();
    });
  }

  /** A topic, in the tree: its row unfolded with the Home cursor on it. The system topic (no row of its own) shows its details. */
  goToTopic(id: string, cursor?: string): void {
    const t = this.tree.topic(id);
    if (!t || t.root) return;
    if (t.machine && t.id === this.tree.systemTopic(t.machine)?.id) return this.showTopic(id, { focus: true });
    this.following = { kind: "t", id };
    if (this.mode() !== this.tree.modeOf(id)) this.setMode(this.tree.modeOf(id));
    this.pane = "home";
    this.reveal(id);
    if (isFolded(this.tree, id, this.saved.folds)) this.setFold(id, false);
    if (cursor && this.keysOf("home").includes(cursor)) this.setCursor("home", cursor, "center");
  }

  /** The open tab of Home: a machine's only while the instance has that machine. */
  mode(): Mode {
    // What was opened last is followed as soon as it and its topic are known (a link at load, a push).
    if (this.following) {
      const topicId = this.following.kind === "c" ? this.store.conversations.get(this.following.id)?.topic_id : this.following.id;
      const topic = this.tree.topic(topicId);
      if (topic) {
        this.following = null;
        if (this.tree.hasSystem()) {
          const mode = this.tree.modeOf(topic.id);
          if (mode !== this.saved.mode) {
            this.saved.mode = mode;
            this.cursor.home = null;
          }
        }
      }
    }
    const modes = this.tree.modes();
    if (this.saved.mode === "system") return modes[1] ?? "agents";
    return modes.includes(this.saved.mode) ? this.saved.mode : "agents";
  }

  /** The tab *step* places left (-1) or right (+1) of the open one, stopping at the ends. */
  modeBeside(step: number): Mode {
    const modes = this.tree.modes();
    const at = modes.indexOf(this.mode());
    return modes[Math.max(0, Math.min(modes.length - 1, at + step))];
  }

  setMode(mode: Mode): void {
    if (mode === this.mode() || !this.tree.modes().includes(mode)) return;
    this.saved.mode = mode;
    this.cursor.home = null;
    this.pane = "home";
    this.save();
    this.redraw();
  }

  /** Home's tabs in this order on every client (`Settings.tab_order`, 2.45; Alan, 2026-12-21). */
  setTabOrder(modes: Mode[]): void {
    this.requests.patchSettings({ tab_order: modes })
      .catch((e) => this.say(`Couldn't reorder the tabs: ${e instanceof Error ? e.message : String(e)}`));
  }

  /** Opening something of the other mode (a push, search, a link) switches Home to it. */
  private following: { kind: "c" | "t"; id: string } | null = null;

  topicRows(): Row[] {
    const id = this.shownTopicId();
    const older = id ? this.older[id] : undefined, trash = id ? this.trash[id] : undefined;
    return this.memo("topic", [id, this.saved.showClosed, this.saved.listFolds, older, trash], () => {
      if (!id) return [];
      return topicRows(this.tree, id, {
        showClosed: this.saved.showClosed, folds: this.saved.listFolds, older: !!older, moreOlder: !!older?.more,
        trash: !!trash, moreTrash: !!trash?.more,
      });
    });
  }

  convRows(): ConvRow[] {
    const id = this.convId;
    // Of the live turn only which it is and whether its reply has started count (`inlineSteers`), not the text as it grows.
    const live = id ? this.store.liveTurn(id) : undefined;
    const deps = [id, live, live?.turn_id, !live?.text, this.dictations.queue, this.held];
    return this.memo("conv", deps, () => {
      if (!id) return [];
      const rows: ConvRow[] = [];
      if (!id.includes(":")) {
        if (this.store.earlier.get(id) === "more") rows.push({ key: "e:earlier", kind: "earlier" });
        const all = this.store.messages.get(id) ?? [];
        // A steered message of the running turn is drawn among its live steps instead, and one the agent has not
        // read yet under them (`LiveTurn`).
        const conv = this.conversation(id);
        const inline = new Set([...inlineSteers(all, conv, live), ...heldMessages(all, conv)].map((m) => m.id));
        const list = inline.size ? all.filter((m) => !inline.has(m.id)) : all;
        for (let i = 0; i < list.length; i++) {
          const message = list[i], next = list[i + 1];
          const run = startsRun(message, list[i - 1]);
          if (message.kind === "activity" && message.turn_id !== null && next?.turn_id === message.turn_id && next.role === "agent" && next.kind === "text") {
            rows.push({ key: `m:${next.id}`, kind: "message", message: next, activity: message, run });
            i++;
          } else rows.push({ key: `m:${message.id}`, kind: "message", message, run });
        }
      }
      for (const out of this.store.outgoingFor(id)) rows.push({ key: `o:${out.client_id}`, kind: "outgoing", out });
      rows.push(...this.waitingRows(id));
      return rows;
    });
  }

  /** The topic the list pane shows; null until one is opened (the root is never shown). */
  shownTopicId(): string | null {
    const t = this.topicId ? this.store.topics.get(this.topicId) : undefined;
    return t && !t.root ? t.id : null;
  }

  /** The server offers this (`Server.capabilities`); what is missing is hidden. */
  can(capability: string): boolean {
    return this.store.server?.capabilities.includes(capability) ?? false;
  }

  /** An action the server's capabilities allow: the menus and the key lists leave out the others. */
  offers(action: string): boolean {
    if (action === "ask") return this.can("route");
    if (action === "topic-instructions") return this.can("instructions");
    if (action.startsWith("call") || action === "conversation-voice-model") return this.can("calls");
    return true;
  }

  /** The keys of the rows the cursor can be on, in order. */
  keysOf(pane: Pane): string[] {
    if (pane === "conv") return this.convRows().map((r) => r.key);
    return (pane === "home" ? this.homeRows() : this.topicRows()).filter(focusable).map((r) => r.key);
  }

  /** The cursor of a pane: where it was put, else the first row. The conversation has none: its keys scroll it. */
  cursorOf(pane: Pane): string | null {
    if (pane === "conv") return null;
    const keys = this.keysOf(pane);
    const at = this.cursor[pane];
    if (at && keys.includes(at)) return at;
    if (!keys.length) return null;
    return keys[0];
  }

  rowAt(pane: "home" | "topic"): Row | undefined {
    const key = this.cursorOf(pane);
    return (pane === "home" ? this.homeRows() : this.topicRows()).find((r) => r.key === key);
  }

  setCursor(pane: Pane, key: string | null, block: "nearest" | "center" | "start" | "end" = "nearest"): void {
    if (pane === "conv") return this.showMessage(key, block);
    this.cursor[pane] = key;
    this.scroll = { pane, block };
    this.redraw();
  }

  /** Scrolls the conversation to a message (it never selects one) and holds it there. */
  showMessage(key: string | null, block: "nearest" | "center" | "start" | "end" = "center"): void {
    if (!key) return;
    this.stopGlide();
    this.convHeld = true;
    this.scroll = { pane: "conv", block, key };
    this.redraw();
  }

  focusPane(pane: Pane): void {
    if (pane === "conv" && !this.convId) return;
    if (pane !== "home") this.right = pane;
    this.pane = pane;
    this.scroll = { pane, block: "nearest" };
    this.blurInput();
    this.redraw();
  }

  private blurInput(): void {
    const el = document.activeElement;
    if (el instanceof HTMLElement && el !== document.body) el.blur();
  }

  /** After every change of the store: follow a new conversation to its stored id, keep things valid. */
  private settle(): void {
    const online = this.store.conn === "online";
    if (online && !this.wasOnline) {
      this.wasOnline = true;
      void this.loadModels();
    } else if (!online) {
      this.wasOnline = false;
    }
    if (this.heldForStart.size) this.sendHeldForStart();
    if (this.convId?.startsWith("new:")) {
      const made = this.store.created.get(this.convId.slice(4));
      if (made) {
        this.convId = made;
        this.convHeld = false;
        this.remember(made);
        void this.requests.openConversation(made).catch(() => undefined);
        this.pushJump();
        this.redraw();
      }
    }
    if (this.seek && this.convId === this.seek.convId) {
      const key = `m:${this.seek.messageId}`;
      if (this.keysOf("conv").includes(key)) {
        this.seek = null;
        this.setCursor("conv", key, "center");
      }
    }
  }

  // ------------------------------------------------------------ going places

  private place(): Place {
    return { topicId: this.topicId, convId: this.convId, pane: this.pane };
  }

  private pushJump(): void {
    const now = this.place();
    const head = this.jumps[this.jumpAt];
    if (head && head.topicId === now.topicId && head.convId === now.convId) {
      head.pane = now.pane;
    } else {
      this.jumps = [...this.jumps.slice(0, this.jumpAt + 1), now].slice(-100);
      this.jumpAt = this.jumps.length - 1;
    }
    this.save();
    const hash = now.convId && !now.convId.includes(":") ? `#/c/${now.convId}` : now.topicId ? `#/t/${now.topicId}` : "#/";
    if (location.hash !== hash) history.replaceState(history.state, "", hash); // the state marks a narrow window's pane entry (Shell)
  }

  private remember(convId: string): void {
    this.saved.recents = [convId, ...this.saved.recents.filter((x) => x !== convId)].slice(0, 30);
    this.save();
  }

  /** Shows a topic in the list pane. */
  showTopic(id: string, opts: { focus?: boolean; cursor?: string | null; jump?: boolean } = {}): void {
    if (!this.store.topics.has(id)) return;
    this.topicId = id;
    this.following = { kind: "t", id };
    this.cursor.topic = opts.cursor ?? null;
    if (opts.focus) {
      this.pane = "topic";
      this.right = "topic";
    }
    this.scroll = { pane: "topic", block: "nearest" };
    if (opts.jump !== false) this.pushJump();
    this.redraw();
  }

  /** Opens a conversation in the conversation pane and gives it the keys. */
  openConversation(id: string, opts: { messageId?: string; jump?: boolean; focus?: boolean } = {}): void {
    // A tapped notification brings the page back, which starts it at the reply, and then opens the conversation on screen.
    const again = !opts.messageId && this.convId === id && (this.wide || this.pane === "conv") && this.started?.convId === id && this.store.serverNow() - this.started.at < 5;
    this.convId = id;
    if (!again) {
      this.convHeld = false;
      this.opening = opts.messageId ? null : this.openingOf(id);
    }
    if (this.pane !== "conv") this.convBack = this.pane;
    if (opts.focus !== false) this.pane = "conv";
    this.right = "conv";
    this.blurInput();
    this.noAutoRead.delete(id);
    const conv = this.store.conversations.get(id);
    if (conv) {
      this.topicId = conv.topic_id;
      this.cursor.topic = `c:${id}`;
    }
    this.following = { kind: "c", id };
    this.remember(id);
    if (opts.messageId) {
      this.seek = { convId: id, messageId: opts.messageId };
      this.run(() => this.requests.openAround(id, opts.messageId!));
    } else {
      this.run(() => this.requests.openConversation(id));
    }
    if (opts.jump !== false) this.pushJump();
    this.followInHome(id);
    this.scroll = { pane: "conv", block: "end" };
    this.redraw();
  }

  /**
   * Home's cursor follows the open conversation, however it was opened (a click, Ctrl-o and Ctrl-i, search, a pin,
   * a push), so the sidebar always says where you are (Alan, 2026-12-05): its tab, its topic unfolded, the cursor on
   * its row in the tree. A cursor already on one of its rows (Recent, a pin) stays there. The scroll is left
   * to the pane that has the keys, so this only scrolls Home when Home is not the one being looked at.
   */
  private followInHome(convId: string): void {
    const conv = this.store.conversations.get(convId);
    if (!conv) return; // not known yet: `following` switches the tab once it is
    const mode = this.tree.modeOf(conv.topic_id);
    if (this.tree.hasSystem() && mode !== this.mode()) {
      this.saved.mode = mode;
      this.cursor.home = null;
    }
    const at = this.cursor.home;
    if (at && at.slice(at.indexOf(":") + 1) === convId && /^(tc|run|rec|c|pin):/.test(at) && this.keysOf("home").includes(at)) return;
    const system = this.tree.systemTopic(mode);
    if (system?.id === conv.topic_id) {
      this.cursor.home = `c:${convId}`;
    } else {
      const folds = { ...this.saved.folds };
      for (const t of this.tree.chain(conv.topic_id)) if (isFolded(this.tree, t.id, folds)) folds[t.id] = false;
      this.saved.folds = folds;
      this.cursor.home = `tc:${convId}`;
    }
    this.save();
    if (this.pane !== "home") this.scrollHome = "nearest";
  }

  private openingOf(id: string): Opening {
    return { convId: id, at: this.store.serverNow(), readThrough: this.store.conversations.get(id)?.read_through ?? null };
  }

  /** The page was hidden or came back: what finished meanwhile waited unread, as if the conversation were opened now. */
  pageShown(visible: boolean): void {
    if (!this.convId || this.convId.includes(":")) return;
    // The read mark is taken as the page hides, before coming back moves it.
    if (!visible) this.opening = { ...this.openingOf(this.convId), at: Infinity };
    else if (this.opening?.convId === this.convId) this.opening.at = this.store.serverNow();
    this.redraw();
  }

  /** The row to start the open conversation at, once: the reply that waited unread when it was opened. */
  startReply(): string | null {
    const o = this.opening;
    const conv = o && o.convId === this.convId ? this.store.conversations.get(o.convId) : undefined;
    if (!o || !conv || this.seek || document.visibilityState !== "visible") return null;
    const id = replyToStartAt(this.store.messages.get(o.convId) ?? [], conv, o);
    if (!id) return null;
    this.opening = null;
    this.started = { convId: o.convId, at: this.store.serverNow() };
    return `m:${id}`;
  }

  /** A new conversation in a topic: the pane shows an empty one with the message box ready. */
  draftConversation(topicId: string): void {
    this.convId = `draft:${topicId}`;
    this.convHeld = false;
    if (this.pane !== "conv") this.convBack = this.pane;
    this.pane = "conv";
    this.right = "conv";
    this.wantBox = true;
    this.redraw();
  }

  /** The Back button of a narrow window. */
  goBack(): void {
    if (this.pane === "topic" || (this.pane === "home" && this.right === "topic")) return this.closeDetails();
    this.focusPane(this.pane === "conv" ? this.convBack : "home");
  }

  /** Closes the topic details: the conversation is beside Home again (with the keys, when there is one). */
  closeDetails(): void {
    this.right = "conv";
    this.pane = this.wide && this.convId ? "conv" : "home";
    this.scroll = { pane: this.pane, block: "nearest" };
    this.redraw();
  }

  /** Gives the message box the keys: now if it is drawn, else as soon as it is (never a frame later, so nothing typed is lost). */
  focusBox(): void {
    const box = document.getElementById("message-box");
    if (box) box.focus();
    else this.wantBox = true;
    this.redraw();
  }

  private restore(place: Place): void {
    this.topicId = place.topicId;
    this.convId = place.convId;
    this.convHeld = false;
    this.opening = place.convId && !place.convId.includes(":") ? this.openingOf(place.convId) : null;
    this.pane = place.pane === "conv" && !place.convId ? "home" : place.pane;
    this.right = this.pane === "topic" ? "topic" : "conv";
    if (place.convId && !place.convId.includes(":")) {
      this.run(() => this.requests.openConversation(place.convId!));
      this.followInHome(place.convId);
    }
    this.save();
    this.redraw();
  }

  /** At start: where the address says, else where Alan was. */
  restoreStart(): void {
    const m = /^#\/(c|t)\/(.+)$/.exec(location.hash);
    if (m && m[1] === "c") this.openConversation(m[2], { focus: true });
    else if (m && m[1] === "t") this.goToTopic(m[2]);
    else if (this.saved.place && this.wide) {
      const p = this.saved.place;
      this.topicId = p.topicId;
      if (p.convId) this.openConversation(p.convId, { focus: false });
      this.pane = "home";
    }
    this.redraw();
  }

  // ------------------------------------------------------------ what an action acts on

  conversation(id: string | null = this.convId): Conversation | undefined {
    return id ? this.store.conversations.get(id) : undefined;
  }

  /** Whose model the open conversation's next turn runs on (`modelProvider`, as its top bar names it; a draft's is
   *  its topic's): the usage meter colors that provider's mark. Null with no conversation open or an unknown model. */
  convProvider(): ReturnType<typeof modelProvider> {
    if (!this.convId) return null;
    const conv = this.conversation();
    const topicModel = this.store.topics.get(this.convTopicId() ?? "")?.resolved?.model?.value;
    const model = headerModel(conv?.model_override, conv?.model, typeof topicModel === "string" ? topicModel : null);
    return model ? modelProvider(model) : null;
  }

  /** The topic the open conversation pane belongs to (also for a draft). */
  convTopicId(): string | null {
    const id = this.convId;
    if (!id) return null;
    if (id.startsWith("draft:")) return id.slice(6);
    if (id.startsWith("new:")) return this.store.outbox.find((o) => o.client_id === id.slice(4))?.topic_id ?? null;
    return this.conversation()?.topic_id ?? null;
  }

  private targetConv(ctx?: Partial<Context>): Conversation | undefined {
    if (ctx?.convId) return this.conversation(ctx.convId);
    if (this.pane !== "conv") {
      const id = rowConversationId(this.rowAt(this.pane));
      if (id) return this.conversation(id);
    }
    return this.conversation();
  }

  private targetTopic(ctx?: Partial<Context>): Topic | undefined {
    if (ctx?.topicId) return this.store.topics.get(ctx.topicId);
    if (this.pane === "conv") return this.tree.topic(this.convTopicId());
    const row = this.rowAt(this.pane);
    if (row?.kind === "topic" || (row?.kind === "pin" && row.pin.kind === "topic")) return this.tree.topic(rowTopicId(row));
    if (this.pane === "topic") return this.tree.topic(this.shownTopicId());
    return this.tree.topic(rowTopicId(row) ?? this.conversation(rowConversationId(row))?.topic_id);
  }

  // ------------------------------------------------------------ moving the cursor

  private move(delta: number): void {
    const pane = this.pane;
    if (pane === "conv") {
      // the conversation has no cursor: j and k scroll it smoothly, and k at the top pages in earlier messages
      const box = this.scroller(pane);
      if (delta < 0 && box && box.scrollTop <= 0 && this.keysOf(pane)[0] === "e:earlier") return this.loadEarlier();
      if (Math.abs(delta) === 1 && this.pressCode && box) return this.startHold(box, delta > 0 ? 1 : -1, this.pressCode);
      return this.glideBy(delta * LINE_STEP);
    }
    const keys = this.keysOf(pane);
    if (!keys.length) return;
    const at = Math.max(0, keys.indexOf(this.cursorOf(pane) ?? ""));
    const to = Math.min(keys.length - 1, Math.max(0, at + delta));
    this.setCursor(pane, keys[to]);
  }

  scroller(pane: Pane): HTMLElement | null {
    return document.querySelector(`[data-pane="${pane}"] [data-scroller]`);
  }

  rowEl(pane: Pane, key: string): HTMLElement | null {
    return document.querySelector(`[data-pane="${pane}"] [data-key="${CSS.escape(key)}"]`);
  }

  private visibleKeys(pane: Pane): string[] {
    const box = this.scroller(pane)?.getBoundingClientRect();
    if (!box) return [];
    return this.keysOf(pane).filter((key) => {
      const r = this.rowEl(pane, key)?.getBoundingClientRect();
      return r && r.bottom > box.top + 2 && r.top < box.bottom - 2;
    });
  }

  private page(fraction: number): void {
    const pane = this.pane;
    if (pane === "conv") {
      const box = this.scroller(pane);
      if (box) this.glideBy(box.clientHeight * fraction);
      return;
    }
    const n = Math.max(1, Math.round(this.visibleKeys(pane).length * Math.abs(fraction)));
    this.move(fraction > 0 ? n : -n);
  }

  /** Scrolls the conversation smoothly by `dy` pixels; presses in a row (a held key) add up into one glide. */
  glideBy(dy: number): void {
    const box = this.scroller("conv");
    if (box) this.glide(box, (this.glideTo ?? box.scrollTop) + dy);
  }

  private glide(box: HTMLElement, to: number): void {
    const target = Math.max(0, Math.min(box.scrollHeight - box.clientHeight, to));
    if (typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches) {
      box.scrollTop = target;
      return;
    }
    this.glideTo = target;
    if (this.glideFrame) return;
    const step = () => {
      const goal = this.glideTo;
      const d = goal === null ? 0 : goal - box.scrollTop;
      if (goal === null || Math.abs(d) < 1 || !box.isConnected) return this.stopGlide(goal !== null && box.isConnected ? box : undefined);
      const before = box.scrollTop;
      box.scrollTop += Math.sign(d) * Math.max(1, Math.abs(d) * GLIDE_EASE);
      if (box.scrollTop === before) return this.stopGlide(); // the end of the pane, or the content moved under it
      this.glideFrame = requestAnimationFrame(step);
    };
    this.glideFrame = requestAnimationFrame(step);
  }

  /** Whether a held key is scrolling the conversation (its auto-repeat is then ignored). */
  holding(code: string): boolean {
    return this.hold?.code === code;
  }

  /** `j` or `k` pressed (no count): scroll at a steady speed until the key is let go (`endHold`). */
  private startHold(box: HTMLElement, dir: 1 | -1, code: string): void {
    const from = this.glideTo ?? box.scrollTop; // quick taps add up: each counts from where the last was heading
    this.stopGlide();
    const start = performance.now();
    let last = start, pos = box.scrollTop;
    const hold = { code, dir, from, frame: 0 };
    this.hold = hold;
    const step = (now: number) => {
      if (this.hold !== hold || !box.isConnected) return;
      const ramp = Math.min(1, (now - start) / HOLD_RAMP);
      pos += dir * HOLD_SPEED * ramp * Math.min(0.05, (now - last) / 1000);
      last = now;
      const max = box.scrollHeight - box.clientHeight;
      pos = Math.max(0, Math.min(max, pos));
      box.scrollTop = pos;
      if (dir < 0 && pos <= 0 && this.keysOf("conv")[0] === "e:earlier") {
        this.hold = null;
        return this.loadEarlier();
      }
      hold.frame = requestAnimationFrame(step);
    };
    hold.frame = requestAnimationFrame(step);
  }

  /** The held key was let go: the scroll stops there. A tap still moves at least one step. */
  endHold(code?: string): void {
    const hold = this.hold;
    if (!hold || (code !== undefined && code !== hold.code)) return;
    cancelAnimationFrame(hold.frame);
    this.hold = null;
    const box = this.scroller("conv");
    if (!box) return;
    const moved = (box.scrollTop - hold.from) * hold.dir;
    if (moved < LINE_STEP) this.glide(box, hold.from + hold.dir * LINE_STEP);
  }

  /** Ends a running glide (a wheel or touch scroll takes over; earlier messages load), landing on its goal when given the box. */
  stopGlide(box?: HTMLElement): void {
    if (this.hold) {
      cancelAnimationFrame(this.hold.frame);
      this.hold = null;
    }
    if (box && this.glideTo !== null) box.scrollTop = this.glideTo;
    if (this.glideFrame) cancelAnimationFrame(this.glideFrame);
    this.glideFrame = 0;
    this.glideTo = null;
  }

  private screen(where: "top" | "middle" | "bottom"): void {
    if (this.pane === "conv") return;
    const seen = this.visibleKeys(this.pane);
    if (!seen.length) return;
    const i = where === "top" ? 0 : where === "bottom" ? seen.length - 1 : Math.floor((seen.length - 1) / 2);
    this.setCursor(this.pane, seen[i]);
  }

  private loadEarlier(): void {
    const id = this.convId;
    if (!id || id.includes(":")) return;
    this.stopGlide();
    const box = this.scroller("conv");
    const before = box ? box.scrollHeight - box.scrollTop : 0;
    this.run(async () => {
      await this.requests.loadEarlier(id);
      requestAnimationFrame(() => {
        if (box) box.scrollTop = box.scrollHeight - before;
      });
    });
  }

  // ------------------------------------------------------------ folds

  /** Whether a topic is folded in a pane: the tree and the list pane each keep their own. */
  foldedIn(pane: "home" | "topic", id: string): boolean {
    return pane === "home" ? isFolded(this.tree, id, this.saved.folds) : this.saved.listFolds[id] ?? true;
  }

  setFold(id: string, folded: boolean, pane: "home" | "topic" = "home"): void {
    if (pane === "home") this.saved.folds = { ...this.saved.folds, [id]: folded };
    else this.saved.listFolds = { ...this.saved.listFolds, [id]: folded };
    this.save();
    this.redraw();
  }

  /** The arrow: unfolds or folds in place. It never navigates. */
  toggleFold(id: string, pane: "home" | "topic" = "home"): void {
    this.setFold(id, !this.foldedIn(pane, id), pane);
  }

  /** Whether a summarised message shows its full report. */
  reportOpen(messageId: string): boolean {
    return this.openReports.has(messageId);
  }

  /** Open or close (default: toggle) a summarised message's full report. */
  setReportOpen(messageId: string, open = !this.openReports.has(messageId)): void {
    if (open) this.openReports.add(messageId);
    else this.openReports.delete(messageId);
    this.redraw();
  }

  /** The topic a fold key acts on: the row's, or for a conversation nested under one, its topic. */
  private foldTarget(): { pane: "home" | "topic"; id: string } | null {
    if (this.pane === "conv") return null;
    const row = this.rowAt(this.pane);
    if (row?.kind === "topic") return row.foldable ? { pane: this.pane, id: row.topic.id } : null;
    if (row?.kind === "conv" && row.where === "tree") return { pane: this.pane, id: row.conv.topic_id };
    return null;
  }

  private foldAll(folded: boolean): void {
    const folds: Record<string, boolean> = {};
    for (const id of this.store.topics.keys()) folds[id] = folded;
    if (this.pane === "topic") this.saved.listFolds = folds;
    else this.saved.folds = folds;
    this.save();
    this.redraw();
  }

  /** Unfolds whatever hides a topic's row in the tree and puts the Home cursor on it. */
  reveal(topicId: string): void {
    const chain = this.tree.chain(topicId);
    for (const t of chain.slice(0, -1)) if (isFolded(this.tree, t.id, this.saved.folds)) this.saved.folds = { ...this.saved.folds, [t.id]: false };
    this.save();
    this.setCursor("home", `t:${topicId}`);
  }

  // ------------------------------------------------------------ the actions

  act(id: string, count: number | null = null, ctx?: Partial<Context>): void {
    const n = count ?? 1;
    const store = this.store, tree = this.tree, outbox = this.outbox, requests = this.requests;
    switch (id) {
      case "down": return this.move(n);
      case "up": return this.move(-n);
      case "first": {
        const keys = this.keysOf(this.pane);
        if (this.pane !== "conv") return this.setCursor(this.pane, keys[0] ?? null);
        if (keys[0] === "e:earlier") this.loadEarlier();
        else this.glideBy(-Infinity);
        return;
      }
      case "last": {
        const keys = this.keysOf(this.pane);
        if (this.pane !== "conv") return this.setCursor(this.pane, keys[keys.length - 1] ?? null, "end");
        this.convHeld = false;
        return this.glideBy(Infinity);
      }
      case "half-down": return this.page(0.5);
      case "half-up": return this.page(-0.5);
      case "page-down": return this.page(1);
      case "page-up": return this.page(-1);
      case "screen-top": return this.screen("top");
      case "screen-middle": return this.screen("middle");
      case "screen-bottom": return this.screen("bottom");
      case "scroll-middle": return this.pane === "conv" ? undefined : this.setCursor(this.pane, this.cursorOf(this.pane), "center");
      case "scroll-top": return this.pane === "conv" ? undefined : this.setCursor(this.pane, this.cursorOf(this.pane), "start");
      case "scroll-bottom": return this.pane === "conv" ? undefined : this.setCursor(this.pane, this.cursorOf(this.pane), "end");
      case "pane-left": return this.focusPane("home");
      case "pane-right": return this.focusPane(this.right === "topic" && this.shownTopicId() ? "topic" : "conv");
      case "focus-box":
      case "insert":
        if (!this.convId) return this.act(this.shownTopicId() ? "conversation-new" : "ask");
        this.pane = "conv";
        this.redraw();
        return this.focusBox();
      case "focus-messages": return this.focusPane("conv");
      case "open": return this.open(this.pane, this.cursorOf(this.pane), { keys: true });
      case "unfold": return this.unfold();
      case "fold-or-parent": return this.foldOrParent();
      case "fold-toggle": case "fold-open": case "fold-close": {
        const t = this.foldTarget();
        if (!t) return;
        const folded = id === "fold-toggle" ? !this.foldedIn(t.pane, t.id) : id === "fold-close";
        this.setFold(t.id, folded, t.pane);
        if (folded) this.setCursor(t.pane, `t:${t.id}`);
        return;
      }
      case "fold-all": return this.foldAll(true);
      case "unfold-all": return this.foldAll(false);
      case "parent": return this.parent();
      case "flash": return this.startFlash();
      case "back": case "forward": {
        const to = this.jumpAt + (id === "back" ? -1 : 1);
        if (to < 0 || to >= this.jumps.length) return;
        this.jumpAt = to;
        return this.restore(this.jumps[to]);
      }

      case "next-needs": case "prev-needs": case "next-unread": case "prev-unread": case "next-running": case "prev-running":
      case "next-topic": case "prev-topic": case "next-conversation": case "prev-conversation": case "next-mine": case "prev-mine":
        this.lastBracket = id.slice(5);
        return this.bracket(id.slice(5), id.startsWith("next") ? 1 : -1);
      case "repeat": case "repeat-back":
        if (this.lastBracket) this.bracket(this.lastBracket, id === "repeat" ? 1 : -1);
        return;

      case "find-topic": return this.pick("topics");
      case "find-live": return this.pick("live");
      case "find-conversation": return this.pick("conversations");
      case "find-said": return this.pick("said");
      case "find-here":
        if (!this.conversation()) return this.say("Open a conversation to search inside it.");
        return this.pick("here");
      case "find-recent": return this.pick("recent");
      case "help": return this.pick("help");
      case "pane-keys": return this.pick("pane-keys");
      case "filter":
        this.filter = { pane: this.pane, text: "", editing: true };
        return this.redraw();
      case "filter-next": return this.filterStep(1);
      case "filter-prev": return this.filterStep(-1);

      case "pin-toggle": {
        const onConv = ctx?.convId || (!ctx?.topicId && (this.pane === "conv" || rowConversationId(this.rowAt(this.pane as "home" | "topic"))));
        const conv = onConv ? this.targetConv(ctx) : undefined;
        const topic = conv ? undefined : this.targetTopic(ctx);
        const kind: PinKind = conv ? "conversation" : "topic";
        const target = conv?.id ?? topic?.id;
        if (!target) return;
        return this.run(async () => this.say((await requests.togglePin(kind, target)) ? "Pinned." : "Unpinned."));
      }
      case "pin-1": case "pin-2": case "pin-3": case "pin-4": return this.goPin(Number(id.slice(4)) - 1);
      case "pin-prev": case "pin-next": {
        const pins = store.pins;
        if (!pins.length) return this.say("Nothing is pinned.");
        const at = pins.findIndex((p) => (p.kind === "conversation" ? p.id === this.convId : this.pane !== "conv" && p.id === this.topicId));
        const step = id === "pin-next" ? 1 : -1;
        return this.goPin(at < 0 ? (step > 0 ? 0 : pins.length - 1) : (at + step + pins.length) % pins.length);
      }
      case "pin-list": return this.pick("pins");

      case "escape": return this.escape();
      case "send-now": {
        const conv = this.conversation();
        if (!conv || conv.run !== "running") return;
        return this.run(async () => {
          if (!(await requests.sendNow(conv.id))) this.say("Nothing is waiting any more.");
        });
      }
      case "stop": {
        const conv = this.conversation();
        if (!conv || conv.run === "idle") return;
        return this.run(async () => {
          if (await requests.interrupt(conv.id)) this.say("Stopped.");
        });
      }
      case "toggle-read": {
        const conv = this.targetConv(ctx);
        if (!conv) return;
        if (conv.unread > 0) {
          if (conv.last_message) outbox.markRead(conv.id, conv.last_message.id);
          if (this.pane !== "conv") this.nextUnreadRow();
        } else {
          this.noAutoRead.add(conv.id);
          this.run(() => outbox.markUnread(conv.id));
        }
        return;
      }
      case "needs-you": {
        const first = this.homeRows().find((r) => r.kind === "conv" && r.where === "recent" && r.conv.bucket === "needs_you");
        if (!first) return this.say("Nothing needs you.");
        this.pane = "home";
        return this.setCursor("home", first.key, "center");
      }
      case "mode-toggle":
        if (!tree.hasSystem()) return this.say("This server has no system mode.");
        // The next tab, round to the first after the last.
        return this.setMode(tree.modes()[(tree.modes().indexOf(this.mode()) + 1) % tree.modes().length]);
      case "mode-left": return this.setMode(this.modeBeside(-1));
      case "mode-right":
        if (!tree.hasSystem()) return this.say("This server has no system mode.");
        return this.setMode(this.modeBeside(1));
      case "ask":
        // System mode is never routed to: a new conversation there is one in the system topic.
        if (tree.systemTopic(this.mode())) return this.draftConversation(tree.systemTopic(this.mode())!.id);
        if (!this.can("route")) return this.say("This server cannot route a message. Open a topic and start a conversation there.");
        this.overlay = {
          kind: "prompt", title: "Ask", value: "", placeholder: "Claub sends it to the topic and conversation it belongs in", action: "Send", multiline: true,
          submit: (text) => this.ask(text), dictate: "ask",
        };
        return this.redraw();
      case "reminder-done": case "reminder-snooze": {
        const conv = this.targetConv(ctx);
        const reminder = conv ? openReminder(store, conv.id) : null;
        if (!reminder) return this.say("No open reminder here.");
        return this.run(() => requests.reminderAction(reminder.id, id === "reminder-done" ? "done" : "snooze"));
      }

      case "topic-details": {
        const topic = this.targetTopic(ctx);
        if (topic && !topic.root) this.showTopic(topic.id, { focus: true });
        return;
      }
      case "conversation-new": {
        // In a topic: a new conversation there. With no topic (Home, nothing under the cursor): Ask.
        const topic = this.targetTopic(ctx);
        if (topic && !topic.root) return this.draftConversation(topic.id);
        return this.act("ask");
      }
      case "conversation-model": {
        const conv = this.targetConv(ctx);
        const draft = !conv && !ctx?.convId && this.pane === "conv" && this.convId?.startsWith("draft:") ? this.convId : null;
        if (draft) {
          // Not sent yet: the model goes with its first message.
          const inherited = this.tree.topic(draft.slice(6))?.resolved.model?.value;
          const current = this.draftModels.get(draft) ?? "";
          return this.prompt("Model for this conversation", current, "Set", (model) => {
            const own = model.trim() === "-" ? "" : model.trim();
            if (own) this.draftModels.set(draft, own); else this.draftModels.delete(draft);
            this.redraw();
          }, {
            placeholder: `The topic's: ${typeof inherited === "string" ? inherited : "the default"}. A dash clears it.`,
            pickModel: true,
            clearLabel: current ? "Use topic default" : undefined,
          });
        }
        if (!conv) return;
        const inherited = this.tree.topic(conv.topic_id)?.resolved.model?.value;
        return this.prompt("Model for this conversation", conv.model_override ?? "", "Set", (model) => this.run(async () => {
          await requests.patchConversation(conv.id, { model_override: model === "-" ? null : model });
          this.say(model === "-" ? "It uses its topic's model again." : `Model: ${model}.`);
        }), {
          placeholder: `The topic's: ${typeof inherited === "string" ? inherited : "the default"}. A dash clears it.`,
          pickModel: true,
          clearLabel: conv.model_override ? "Use topic default" : undefined,
        });
      }
      case "dictate-option": return this.dictateHere(); // picked from the help picker: as a tap of Option
      case "conversation-model-effort": {
        const conv = this.targetConv(ctx);
        if (!conv) return;
        this.overlay = { kind: "model-effort", convId: conv.id };
        return this.redraw();
      }
      case "conversation-effort": {
        const conv = this.targetConv(ctx);
        const draft = !conv && !ctx?.convId && this.pane === "conv" && this.convId?.startsWith("draft:") ? this.convId : null;
        if (draft) {
          const inherited = this.tree.topic(draft.slice(6))?.resolved.effort?.value;
          const current = this.draftEfforts.get(draft) ?? "";
          return this.prompt("Effort for this conversation", current, "Set", (effort) => {
            const own = effort.trim() === "-" ? "" : effort.trim();
            if (own) this.draftEfforts.set(draft, own); else this.draftEfforts.delete(draft);
            this.redraw();
          }, {
            placeholder: `The topic's: ${typeof inherited === "string" ? inherited : "the default"}. A dash clears it.`,
            pickEffort: true,
            clearLabel: current ? "Use topic default" : undefined,
          });
        }
        if (!conv) return;
        const inherited = this.tree.topic(conv.topic_id)?.resolved.effort?.value;
        return this.prompt("Effort for this conversation", conv.effort_override ?? "", "Set", (effort) => this.run(async () => {
          await requests.patchConversation(conv.id, { effort_override: effort === "-" ? null : effort });
          this.say(effort === "-" ? "It uses its topic's effort again." : `Effort: ${effort}.`);
        }), {
          placeholder: `The topic's: ${typeof inherited === "string" ? inherited : "the default"}. A dash clears it.`,
          pickEffort: true,
          clearLabel: conv.effort_override ? "Use topic default" : undefined,
        });
      }
      case "conversation-voice-model": {
        const conv = this.targetConv(ctx);
        if (!conv) return;
        this.overlay = { kind: "voice-model", target: { conversationId: conv.id }, call: false };
        return this.redraw();
      }
      case "conversation-rename": {
        const conv = this.targetConv(ctx);
        if (!conv) return;
        return this.prompt("Rename the conversation", conv.title, "Rename", (title) => this.run(() => requests.patchConversation(conv.id, { title })));
      }
      case "conversation-move": {
        const conv = this.targetConv(ctx);
        if (conv) this.pick("move-conversation", conv.id);
        return;
      }
      case "conversation-promote": {
        const conv = this.targetConv(ctx);
        if (!conv) return;
        return this.prompt("Make a topic of this conversation", conv.title, "Make topic", (title) => this.run(async () => {
          const topic = await requests.promote(conv.id, title);
          this.reveal(topic.id);
        }));
      }
      case "conversation-trash": {
        const conv = this.targetConv(ctx);
        if (conv) this.run(async () => {
          const trashed = conv.trashed_at !== null;
          await requests.setConversationTrashed(conv.id, !trashed);
          this.say(trashed ? "Restored." : "Moved to trash.");
        });
        return;
      }
      case "conversation-compact": {
        const conv = this.targetConv(ctx);
        if (conv) this.run(async () => {
          await requests.compactConversation(conv.id);
          this.say("Compacting: a divider marks it in the conversation once done.");
        });
        return;
      }
      case "conversation-clear": {
        const conv = this.targetConv(ctx);
        if (conv) this.run(async () => {
          await requests.clearConversation(conv.id);
          this.say("Started over: the next message begins a fresh session. The messages stay.");
        });
        return;
      }

      case "topic-new": {
        const parent = ctx?.topicId === null ? tree.root : this.targetTopic(ctx) ?? tree.root;
        if (!parent) return;
        if (parent.root && !this.can("top_level")) return this.say("This server does not let a client create top-level topics. Open a topic to make one inside it.");
        const under = tree.isRoot(parent) ? "New topic" : `New topic in ${parent.title}`;
        return this.prompt(under, "", "Create", (title) => this.run(async () => {
          const made = await requests.createTopic(parent.id, title);
          if (!tree.isRoot(parent)) this.saved.folds = { ...this.saved.folds, [parent.id]: false };
          this.pane = "home";
          this.reveal(made.id);
        }));
      }
      case "topic-rename": {
        const t = this.targetTopic(ctx);
        if (!t) return;
        return this.prompt("Rename the topic", t.title, "Rename", (title) => this.run(() => requests.patchTopic(t.id, { title })));
      }
      case "topic-move": {
        const t = this.targetTopic(ctx);
        if (t) this.pick("move-topic", t.id);
        return;
      }
      case "topic-up": case "topic-down": {
        const t = this.targetTopic(ctx);
        if (!t || !t.parent_id) return;
        const sibs = tree.children(t.parent_id);
        const at = sibs.findIndex((s) => s.id === t.id);
        const before = id === "topic-up" ? sibs[at - 1] : sibs[at + 2];
        if (id === "topic-up" ? at <= 0 : at >= sibs.length - 1) return;
        return this.run(async () => {
          await requests.moveTopic(t.id, t.parent_id!, before?.id ?? null);
          if (this.pane === "home") this.setCursor("home", `t:${t.id}`);
        });
      }
      case "topic-settings": {
        const t = this.targetTopic(ctx);
        if (t) {
          this.overlay = { kind: "topic-settings", topicId: t.id };
          this.redraw();
        }
        return;
      }
      case "topic-color": case "topic-notify": {
        const t = this.targetTopic(ctx);
        if (t && !t.root) this.pick(id === "topic-color" ? "color" : "notify", t.id);
        return;
      }
      case "topic-log": case "topic-instructions": {
        const t = this.targetTopic(ctx);
        if (!t || t.root) return;
        if (id === "topic-instructions" && !this.can("instructions")) return this.say("This server does not offer topic instructions.");
        this.overlay = id === "topic-log" ? { kind: "topic-log", topicId: t.id } : { kind: "instructions", topicId: t.id };
        return this.redraw();
      }
      case "topic-lock": {
        const t = this.targetTopic(ctx);
        if (t) this.run(async () => {
          await requests.patchTopic(t.id, { locked: !t.locked });
          this.say(t.locked ? "Unlocked." : "Locked.");
        });
        return;
      }
      case "topic-close": {
        const t = this.targetTopic(ctx);
        if (t) this.run(async () => {
          const n = await requests.setTopicClosed(t.id, t.state !== "closed");
          const more = n > 1 ? ` with ${n - 1} topic${n > 2 ? "s" : ""} below it` : "";
          this.say(t.state === "closed" ? `Reopened${more}.` : `Closed${more}. Space t c shows closed topics.`);
        });
        return;
      }
      case "show-closed":
        this.saved.showClosed = !this.saved.showClosed;
        this.save();
        return this.redraw();

      case "call": {
        const calls = this.calls;
        if (calls.view?.phase === "ringing") return this.answerCall();
        if (!this.can("calls")) return this.say("This server has no calls.");
        if (calls.busy) return this.say("Another call is in progress.");
        const target = this.callTarget(ctx);
        if (typeof target === "string") return this.say(target);
        return this.startCall(target);
      }
      case "call-voice-model": {
        if (!this.can("calls")) return this.say("This server has no calls.");
        if (this.calls.busy) return this.say("Another call is in progress.");
        const target = this.callTarget(ctx);
        if (typeof target === "string") return this.say(target);
        this.overlay = { kind: "voice-model", target, call: true };
        return this.redraw();
      }
      case "call-mute":
        if (!this.calls.session) return this.say("No call is running.");
        return this.calls.toggleMute();
      case "call-hangup":
        if (!this.calls.busy) return this.say("No call is running.");
        return this.calls.hangup();
      case "call-decline":
        if (this.calls.view?.phase !== "ringing") return this.say("No call is ringing.");
        return this.calls.decline();
      case "call-open": {
        const v = this.calls.view;
        if (!v) return this.say("No call is running.");
        return this.openConversation(v.conversationId);
      }

      case "theme":
        this.saved.theme = this.saved.theme === "system" ? "dark" : this.saved.theme === "dark" ? "light" : "system";
        this.save();
        this.applyTheme();
        return this.say(`Theme: ${this.saved.theme}.`);
      case "numbers":
        this.saved.numbers = !this.saved.numbers;
        this.save();
        return this.redraw();
      case "settings":
        this.overlay = { kind: "settings" };
        return this.redraw();
    }
  }

  /**
   * What a call from here would call: the conversation (in the conversation pane, or on its row),
   * else the topic (a new voice conversation there). A string says why there is nothing to call.
   */
  callTarget(ctx?: Partial<Context>): { conversationId: string } | { topicId: string } | string {
    const onConv = ctx?.convId || (!ctx?.topicId && (this.pane === "conv" || rowConversationId(this.rowAt(this.pane as "home" | "topic"))));
    const conv = onConv ? this.targetConv(ctx) : undefined;
    if (conv) {
      // One in the trash can be called: the call restores it.
      if (conv.closed || this.store.topics.get(conv.topic_id)?.state === "closed") return "The topic is closed. Reopen it to call.";
      return { conversationId: conv.id };
    }
    const topic = this.targetTopic(ctx);
    if (!topic || topic.root) return "Open a topic or a conversation to call.";
    if (topic.state === "closed") return "The topic is closed. Reopen it to call.";
    return { topicId: topic.id };
  }

  /** Whether the call button belongs on a conversation or a topic. */
  canCall(target: { conversationId: string } | { topicId: string }): boolean {
    if (!this.can("calls")) return false;
    return typeof this.callTarget("conversationId" in target ? { convId: target.conversationId } : { topicId: target.topicId }) !== "string";
  }

  /** The model a conversation's calls run on, as the topic resolves it when it has none of its own. */
  topicVoiceModel(topicId: string): string | null {
    return this.topicVoice(topicId, "model");
  }

  /** The effort a conversation's calls run on when it names none: its topic's `voice.effort` (2.39), else medium. */
  topicVoiceEffort(topicId: string): string {
    return this.topicVoice(topicId, "effort") ?? VOICE_EFFORT;
  }

  private topicVoice(topicId: string, key: "model" | "effort"): string | null {
    const voice = this.store.topics.get(topicId)?.resolved.voice?.value;
    const value = voice && typeof voice === "object" && !Array.isArray(voice) ? voice[key] : undefined;
    return typeof value === "string" ? value : null;
  }

  /**
   * "Other model…" of the voice model picker: a model typed by name. With `call`, the call starts on it; else it
   * becomes the conversation's voice model (a dash clears it).
   */
  voiceModelPrompt(target: { conversationId: string } | { topicId: string }, call: boolean): void {
    const conv = "conversationId" in target ? this.store.conversations.get(target.conversationId) : undefined;
    const inherited = this.topicVoiceModel(conv?.topic_id ?? ("topicId" in target ? target.topicId : ""));
    const placeholder = `The topic's: ${inherited ?? "the instance's voice model"}.`;
    if (call) {
      return this.prompt("Call on the model", "", "Call", (model) => this.startCall(target, model.trim() || undefined), { placeholder });
    }
    if (!conv) return;
    this.prompt("Model for this conversation's calls", conv.voice_model_override ?? "", "Set", (model) => this.run(async () => {
      await this.requests.patchConversation(conv.id, { voice_model_override: model === "-" ? null : model });
      this.say(model === "-" ? "Its calls use its topic's voice model again." : `Voice model: ${model}.`);
    }), {
      placeholder: placeholder + " A dash clears it.",
      clearLabel: conv.voice_model_override ? "Use topic default" : undefined,
    });
  }

  /**
   * Calls `target`; with `voiceModel` (2.36) and `voiceEffort` (2.38) on that model and effort, which stay the
   * conversation's voice model and effort.
   */
  startCall(target: { conversationId: string } | { topicId: string }, voiceModel?: string, voiceEffort?: string): void {
    this.calls.start(target, voiceModel, voiceEffort).then(
      (v) => {
        if ("topicId" in target) this.openConversation(v.conversationId);
      },
      (e) => this.say(refusal(e)),
    );
  }

  answerCall(): void {
    this.calls.answer().catch((e) => this.say(refusal(e)));
  }

  applyTheme(): void {
    const t = this.saved.theme;
    if (t === "system") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = t;
    this.redraw();
  }

  get models(): ModelOption[] {
    return this.store.models;
  }

  loadModels(opts: { force?: boolean } = {}): Promise<ModelOption[]> {
    const now = this.store.now() * 1000;
    if (!opts.force) {
      if (this.store.models.length > 0 && now - this.store.modelsAt < MODELS_TTL_MS) {
        return Promise.resolve(this.store.models);
      }
      if (this.store.models.length === 0 && this.modelsCheckedAt > 0 && now - this.modelsCheckedAt < MODELS_EMPTY_BACKOFF_MS) {
        return Promise.resolve(this.store.models);
      }
    }
    if (this.modelsRequest) return this.modelsRequest;
    const req = this.requests.models()
      .then((list) => {
        const at = this.store.now() * 1000;
        this.modelsCheckedAt = at;
        if (list.length > 0) this.store.setModels(list, at);
        return this.store.models;
      })
      .catch(() => {
        this.modelsCheckedAt = this.store.now() * 1000;
        return this.store.models;
      })
      .finally(() => {
        if (this.modelsRequest === req) this.modelsRequest = null;
      });
    this.modelsRequest = req;
    return req;
  }

  private prompt(
    title: string,
    value: string,
    action: string,
    submit: (text: string) => void,
    opts: { placeholder?: string; pickModel?: boolean; pickEffort?: boolean; clearLabel?: string } = {},
  ): void {
    this.overlay = {
      kind: "prompt",
      title,
      value,
      placeholder: opts.placeholder ?? "",
      action,
      submit,
      pickModel: opts.pickModel,
      pickEffort: opts.pickEffort,
      clearLabel: opts.clearLabel,
    };
    this.redraw();
  }

  pick(mode: PickerMode, subject?: string): void {
    this.overlay = { kind: "picker", mode, subject };
    this.redraw();
  }

  closeOverlay(): void {
    if (!this.overlay) return;
    // Closing Ask while it listens drops the dictation (Stop and send is how it is sent).
    const box = this.overlay.kind === "prompt" ? this.overlay.dictate : undefined;
    if (box && this.dictations.of(box)?.state.phase === "listening") this.dictations.cancel();
    this.overlay = null;
    this.redraw();
  }

  private escape(): void {
    if (this.overlay) return this.closeOverlay();
    if (this.flash) {
      this.flash = null;
      return this.redraw();
    }
    if (this.filter) {
      this.filter = null;
      return this.redraw();
    }
    this.blurInput();
  }

  /** Enter in the conversation pane: a dictation into the open conversation (a topic with none open: a new conversation's box); while one listens, Stop and send. */
  dictateHere(): void {
    if (this.dictations.active?.state.phase === "listening") return this.stopDictation();
    const topic = this.shownTopicId();
    const box = this.convId && !this.convId.startsWith("new:") ? this.convId : topic ? `draft:${topic}` : null;
    if (!box) return this.say("Open a conversation or a topic to dictate into.");
    if (!this.can("dictate")) return this.say("This server cannot hear dictation.");
    if (box.startsWith("draft:") && this.convId !== box) this.draftConversation(topic!);
    else { this.pane = "conv"; this.redraw(); }
    this.dictate(box);
  }

  /**
   * Enter or `l` on the cursor row; also a click on a row. From the keys on a wide window a conversation opens beside
   * the list and the cursor stays in the list, so j/k keep moving (`i` starts typing); Enter on the conversation that
   * is already open gives it the keys (Alan, 2026-12-19). A click, or a narrow window, goes into the conversation.
   */
  open(pane: Pane = this.pane, key: string | null = this.cursorOf(pane), opts: { keys?: boolean } = {}): void {
    if (pane === "conv") {
      // Enter in the conversation (not in the box) dictates, as the d key did (Alan, 2026-12-19); a click does not.
      if (key === "e:earlier") this.loadEarlier();
      else if (opts.keys) this.dictateHere();
      return;
    }
    const row = (pane === "home" ? this.homeRows() : this.topicRows()).find((r) => r.key === key);
    if (!row) return;
    const openConv = (id: string) => {
      if (!opts.keys || !this.wide) return this.openConversation(id);
      if (this.convId === id) return this.focusPane("conv");
      this.openConversation(id, { focus: false });
    };
    switch (row.kind) {
      case "pin":
        if (row.pin.kind === "conversation") openConv(row.pin.id);
        else this.goToTopic(row.pin.id);
        return;
      case "conv": return openConv(row.conv.id);
      // There is no topic screen to open: a topic folds and unfolds in place; one with nothing below it starts a conversation.
      case "topic": return row.foldable ? this.toggleFold(row.topic.id, pane as "home" | "topic") : this.draftConversation(row.topic.id);
      case "schedule": {
        const s = row.schedule;
        return this.run(async () => {
          await this.requests.setSchedulePaused(s.id, s.state === "active");
          this.say(s.state === "active" ? "Paused." : "Resumed.");
        });
      }
      case "action":
        if (row.action === "new-topic") return this.act("topic-new", null, { topicId: this.tree.systemTopic(this.mode())?.id ?? null });
        if (row.action === "show-closed") return this.act("show-closed");
        if (row.action === "new-conversation") {
          const shown = this.shownTopicId();
          if (shown) this.draftConversation(shown);
          return;
        }
        if (row.action === "older") return row.topicId ? this.showOlder(row.topicId) : this.loadOlder();
        if (row.action === "trash") return this.loadOlder("trash");
        if (row.action === "more-recent" || row.action === "fewer-recent") {
          this.moreRecent = row.action === "more-recent" ? this.moreRecent + RECENT_STEP : 0;
          return this.redraw();
        }
    }
  }

  private loadOlder(scope: "all" | "trash" = "all"): void {
    const id = this.shownTopicId();
    if (!id) return;
    const pages = scope === "all" ? this.older : this.trash;
    const have = pages[id];
    this.run(async () => {
      const next = await this.requests.olderConversations(id, have?.next ?? null, scope);
      const page = { [id]: { next, more: next !== null } };
      if (scope === "all") this.older = { ...this.older, ...page };
      else this.trash = { ...this.trash, ...page };
      this.redraw();
    });
  }

  /** `l`: unfold the topic in place (already unfolded: step into it). On any other row it opens the row. */
  private unfold(): void {
    const pane = this.pane;
    if (pane === "conv") return;
    const row = this.rowAt(pane);
    if (row?.kind !== "topic") return this.open(pane, this.cursorOf(pane), { keys: true });
    if (!row.foldable) return;
    if (row.folded) return this.setFold(row.topic.id, false, pane);
    const keys = this.keysOf(pane);
    this.setCursor(pane, keys[keys.indexOf(row.key) + 1] ?? row.key);
  }

  /** `h`: fold the topic; already folded (or not a topic), go to the row of its parent. */
  private foldOrParent(): void {
    const pane = this.pane;
    if (pane === "conv") return;
    const row = this.rowAt(pane);
    if (row?.kind === "topic" && !row.folded && row.foldable) return this.setFold(row.topic.id, true, pane);
    if (pane === "topic") {
      // a row nested under an unfolded child topic: up to that topic's row
      const up = row?.kind === "conv" && row.where === "tree" ? row.conv.topic_id : row?.kind === "topic" && row.depth > 0 ? row.topic.parent_id : null;
      if (up) return this.setCursor("topic", `t:${up}`);
    }
    this.parent();
  }

  private parent(): void {
    const tree = this.tree;
    if (this.pane === "home") {
      const row = this.rowAt("home");
      if (row?.kind === "conv" && row.where === "tree") return this.setCursor("home", `t:${row.conv.topic_id}`);
      if (row?.kind === "conv") return this.reveal(row.conv.topic_id);
      if (row?.kind === "topic" && !tree.isTopLevel(row.topic)) return this.setCursor("home", `t:${row.topic.parent_id}`);
      return;
    }
    if (this.pane === "topic") {
      const t = tree.topic(this.shownTopicId());
      if (t && !tree.isTopLevel(t) && t.parent_id) this.showTopic(t.parent_id, { cursor: `t:${t.id}` });
      else if (t) {
        this.pane = "home";
        this.reveal(t.id);
      }
      return;
    }
    const topicId = this.convTopicId();
    if (topicId) this.goToTopic(topicId, this.convId ? `tc:${this.convId}` : undefined);
  }

  private bracket(what: string, step: 1 | -1): void {
    const store = this.store, tree = this.tree;
    const cycle = <T>(list: T[], at: number): T | undefined =>
      list.length ? list[at < 0 ? (step > 0 ? 0 : list.length - 1) : (at + step + list.length) % list.length] : undefined;
    if (what === "needs" || what === "unread" || what === "running") {
      const list = what === "needs" ? needsYou(store) : what === "running" ? running(store)
        : [...store.conversations.values()].filter((c) => c.live && c.attention === "unread").sort((a, b) => b.last_activity_at - a.last_activity_at);
      const here = this.pane === "conv" ? this.convId : rowConversationId(this.rowAt(this.pane)) ?? this.convId;
      const to = cycle(list, list.findIndex((c) => c.id === here));
      if (!to) return this.say(what === "needs" ? "Nothing needs you." : what === "running" ? "Nothing is running." : "Nothing unread.");
      return this.openConversation(to.id);
    }
    if (what === "topic") {
      const t = this.targetTopic();
      if (!t?.parent_id) return;
      const sibs = tree.children(t.parent_id, this.saved.showClosed);
      const to = cycle(sibs, sibs.findIndex((s) => s.id === t.id));
      if (!to || to.id === t.id) return;
      if (this.pane === "home") return this.setCursor("home", `t:${to.id}`);
      return this.showTopic(to.id);
    }
    if (what === "conversation") {
      const topicId = this.pane === "conv" ? this.convTopicId() : this.shownTopicId();
      if (!topicId) return;
      const list = tree.conversationsOf(topicId).filter((c) => c.live || this.older[topicId]);
      const to = cycle(list, list.findIndex((c) => c.id === this.convId));
      if (to) this.openConversation(to.id);
      return;
    }
    if (what === "mine") {
      if (this.pane !== "conv") return;
      const rows = this.convRows();
      const at = rows.findIndex((r) => r.key === this.convAnchor());
      for (let i = at + step; i >= 0 && i < rows.length; i += step) {
        const r = rows[i];
        if (r.kind === "outgoing" || (r.kind === "message" && r.message.role === "user")) return this.setCursor("conv", r.key, "center");
      }
    }
  }

  /** Where the conversation's next/previous moves count from, as it has no cursor: the message at the top of the view. */
  private convAnchor(): string | null {
    const seen = this.visibleKeys("conv");
    return seen[0] ?? null;
  }

  private nextUnreadRow(): void {
    const pane = this.pane as "home" | "topic";
    const rows = (pane === "home" ? this.homeRows() : this.topicRows()).filter(focusable);
    const at = rows.findIndex((r) => r.key === this.cursorOf(pane));
    for (let i = at + 1; i < rows.length; i++) {
      const r = rows[i];
      if (r.kind === "conv" && r.conv.unread > 0) return this.setCursor(pane, r.key);
    }
  }

  private goPin(index: number): void {
    const pin = this.store.pins[index];
    if (!pin) return this.say(`There is no pin ${index + 1}.`);
    if (pin.kind === "conversation") this.openConversation(pin.id);
    else this.goToTopic(pin.id);
  }

  // ------------------------------------------------------------ the flash jump

  // flash.nvim's jump: type the text itself, then the label after the match (src/keys/flash.ts).
  private startFlash(): void {
    const root = document.querySelector(".shell");
    if (!root) return;
    this.flash = { ...EMPTY, screen: readScreen(root, this.pane) };
    this.redraw();
  }

  /** A key while the jump is open. Returns true when it was used. */
  flashKey(token: string): boolean {
    const flash = this.flash;
    if (!flash) return false;
    const root = document.querySelector(".shell");
    if (!root) return this.endFlash();
    // read the screen again: rows may have changed since the last key
    const screen = readScreen(root, this.pane);
    const result = flashStep(flash, token, (p) => screen.search(p), cursorPoint(root, this.pane, this.cursorOf(this.pane)));
    if (result.kind === "continue") {
      this.flash = { ...result.state, screen };
      this.redraw();
    } else if (result.kind === "cancel") this.endFlash();
    else this.flashJump(flash.screen, result.hit);
    return true;
  }

  /** After a scroll or a resize: the same pattern, the matches where they are now. */
  flashRefresh(): void {
    const flash = this.flash;
    const root = document.querySelector(".shell");
    if (!flash || !root || !flash.pattern) return;
    const screen = readScreen(root, this.pane);
    const state = flashSearch(flash, flash.pattern, (p) => screen.search(p), cursorPoint(root, this.pane, this.cursorOf(this.pane)));
    this.flash = { ...state, screen };
    this.redraw();
  }

  private endFlash(): true {
    this.flash = null;
    this.redraw();
    return true;
  }

  private flashJump(screen: FlashScreen, hit: Labelled): void {
    const target = screen.hit(hit.id)?.target;
    this.flash = null;
    if (!target) return this.redraw();
    if (target.kind === "row") {
      this.pane = target.pane;
      this.setCursor(target.pane, target.key);
      return;
    }
    this.redraw();
    target.el.click();
  }

  // ------------------------------------------------------------ the row filter

  rowText(pane: Pane, key: string): string {
    if (pane === "conv") {
      const r = this.convRows().find((x) => x.key === key);
      return r?.kind === "message" ? r.message.text : r?.kind === "outgoing" ? r.out.text : "";
    }
    const r = (pane === "home" ? this.homeRows() : this.topicRows()).find((x) => x.key === key);
    if (!r) return "";
    if (r.kind === "topic") return r.topic.title;
    if (r.kind === "conv") return r.conv.title + " " + r.conv.topic_path.map((s) => s.title).join(" ");
    if (r.kind === "pin") return r.title;
    if (r.kind === "schedule") return r.schedule.prompt;
    if (r.kind === "action") return r.label;
    return "";
  }

  matches(pane: Pane, key: string): boolean {
    const f = this.filter;
    if (!f || f.pane !== pane || !f.text) return false;
    return this.rowText(pane, key).toLowerCase().includes(f.text.toLowerCase());
  }

  setFilterText(text: string): void {
    if (!this.filter) return;
    this.filter = { ...this.filter, text };
    this.filterStep(0);
    this.redraw();
  }

  filterStep(step: 1 | -1 | 0): void {
    const f = this.filter;
    if (!f || !f.text) return;
    const keys = this.keysOf(f.pane);
    const at = Math.max(0, keys.indexOf((f.pane === "conv" ? this.convAnchor() : this.cursorOf(f.pane)) ?? ""));
    for (let i = step === 0 ? 0 : 1; i <= keys.length; i++) {
      const key = keys[(at + (step || 1) * i + keys.length * 2) % keys.length];
      if (this.matches(f.pane, key)) return this.setCursor(f.pane, key);
    }
  }

  // ------------------------------------------------------------ sending and reading

  startConversation(topicId: string, text: string, startDir?: string): void {
    this.showPending(this.outbox.startConversation(topicId, text, { startDir }));
  }

  /** What a draft (`draft:<topic id>`) names of its own, taken from it as its first message goes. */
  private takeDraftOwn(draftId: string): { startDir?: string; model?: string; effort?: string } {
    const startDir = this.startDirs.get(draftId)?.trim() || undefined;
    const model = this.draftModels.get(draftId)?.trim() || undefined;
    const effort = this.draftEfforts.get(draftId)?.trim() || undefined;
    this.startDirs.delete(draftId);
    this.draftModels.delete(draftId);
    this.draftEfforts.delete(draftId);
    return { startDir, model, effort };
  }

  /**
   * Starts dictating into the message box `box` (a conversation id, `draft:<topic>`, or `ask`). From
   * the tap itself. What the box holds (`typed`; a message box's saved draft by default) is the start
   * of the message: the box is emptied, and it comes back if nothing is sent. False: it did not start
   * (and took nothing).
   */
  dictate(box: string, typed = box === "ask" ? "" : this.store.drafts.get(box) ?? ""): boolean {
    const refused = !this.can("dictate") ? "This server cannot hear dictation." : this.calls.session || this.calls.dialing ? "Not during a call." : null;
    if (refused) {
      this.say(refused);
      return false;
    }
    if (this.dictations.starting) return false;
    const target: DictationTarget = box === "ask" ? { kind: "ask" } : box.startsWith("draft:") ? { kind: "new", topicId: box.slice(6) } : { kind: "conversation", id: box };
    if (box !== "ask" && typed) {
      this.store.setDraft(box, "");
      this.draftsChanged++;
    }
    void this.dictations.start(target, typed);
    return true;
  }

  /** Moves when the app changes a box's saved draft itself (a dictation takes it, or gives it back): the box shows it again. */
  draftsChanged = 0;
  /** Typed text a dictation in Ask gave back, for the Ask dialog to show (it keeps no saved draft). */
  askTyped: string | null = null;

  /** What the app does for its dictations; the tests hand the same to theirs. */
  protected dictationHooks(): Pick<DictationsEnv, "deliver" | "ended" | "stopped" | "ready" | "restore"> {
    return {
      deliver: (d, text) => this.deliverDictation(d, text),
      ended: (d) => this.dictationEnded(d),
      stopped: (d) => this.attaching.claim(targetKey(d.target), d.id),
      ready: (d) => this.attaching.settled(targetKey(d.target), d.id),
      restore: (d, typed) => this.giveBackTyped(targetKey(d.target), typed),
    };
  }

  /** A dictation sent nothing: the text typed before it goes back to its box, before what was typed there since. */
  private giveBackTyped(box: string, typed: string): void {
    if (box === "ask") this.askTyped = typedBack(typed, this.askTyped ?? "");
    else this.store.setDraft(box, typedBack(typed, this.store.drafts.get(box) ?? ""));
    this.draftsChanged++;
    this.redraw();
  }

  /** Stop and send. In Ask the dialog closes; the words are sent (and followed there) once Claub has them all. */
  stopDictation(): void {
    const d = this.dictations.active;
    if (!d) return;
    this.dictations.stop();
    if (d.key === "ask") {
      this.dictationFrom = this.convId;
      if (this.overlay?.kind === "prompt") this.overlay = null;
      if (this.dictations.queue.length) this.say("Transcribing… it is sent when Claub has all of it.");
    }
    this.redraw();
  }

  /** Where the pane was when Ask's dictation was stopped: it follows the message only if it is still there. */
  private dictationFrom: string | null = null;

  /** Sends dictated words, with the files picked in their box until Stop and send (they wait there while it is transcribed). */
  private deliverDictation(d: DictationRef, text: string): void {
    const target = d.target;
    const box = targetKey(target);
    const files = this.attaching.ready(box, d.id);
    this.attaching.took(box, d.id);
    if (target.kind === "ask") {
      const clientId = this.outbox.route(text);
      if (this.convId === this.dictationFrom && !this.overlay) this.showPending(clientId);
      return;
    }
    this.sendInto(box, text, files);
    if (target.kind === "conversation" && this.convId === target.id) {
      this.wantBottom = true;
      this.scroll = { pane: "conv", block: "end" };
    }
  }

  /**
   * Messages typed in a box while its dictations were still being transcribed, in order, each after
   * the dictation it waits for (`after`). They go after those words, and into the conversation they
   * start (2026-12-09: a typed message went first and, on a new conversation, started one of its own).
   */
  private held: { after: number; box: string; key: string; text: string }[] = [];
  private nextHeld = 1;
  /** Held messages waiting for the conversation their first message is making, by its `client_id`. */
  private heldForStart = new Map<string, { text: string; files: Attachment[] }[]>();
  /**
   * The conversation a new conversation's box (`draft:<topic>`) is making, by box: the `client_id` of
   * its first message. Its later dictations and messages typed meanwhile go into it, not a new one.
   */
  private startedFrom = new Map<string, string>();

  /** Sends `text` from the box: into its conversation, the one its first message is making, or as that first message. */
  private sendInto(box: string, text: string, files: Attachment[]): void {
    if (!box.startsWith("draft:")) {
      this.outbox.send(box, text, files);
      return;
    }
    const started = this.startedFrom.get(box);
    if (started) {
      const list = this.heldForStart.get(started) ?? [];
      list.push({ text, files });
      this.heldForStart.set(started, list);
      this.sendHeldForStart();
      return;
    }
    const clientId = this.outbox.startConversation(box.slice(6), text, this.takeDraftOwn(box), files);
    this.startedFrom.set(box, clientId);
    if (this.convId === box) this.showPending(clientId);
  }

  /**
   * A dictation is over: what is left of its files (a failed upload, or all when it sent nothing) is
   * its box's again, and once the box has none left, its next message makes a conversation of its own again.
   */
  private dictationEnded(d: DictationRef): void {
    const box = targetKey(d.target);
    this.attaching.release(box, d.id);
    if (!this.dictations.queue.some((d) => d.key === box)) this.startedFrom.delete(box);
    this.redraw();
  }

  /** The boxes whose dictations show in the pane `id`: its own, and a new conversation's box once it is being made. */
  private boxesOf(id: string): string[] {
    const boxes = [id];
    for (const [box, clientId] of this.startedFrom) {
      if (id === `new:${clientId}` || this.store.created.get(clientId) === id) boxes.push(box);
    }
    return boxes;
  }

  /** The pane's dictations still being transcribed, each followed by what was typed after it. */
  private waitingRows(id: string): ConvRow[] {
    const boxes = this.boxesOf(id);
    const rows: ConvRow[] = [];
    const held = this.held.filter((h) => boxes.includes(h.box));
    for (const d of this.dictations.queue) {
      if (!boxes.includes(d.key) || d === this.dictations.active) continue;
      rows.push({ key: `d:${d.id}`, kind: "dictating", text: d.state.text });
      for (const h of held) if (h.after === d.id) rows.push({ key: `h:${h.key}`, kind: "dictating", text: h.text, typed: true });
    }
    return rows;
  }

  /** Sends the held messages whose conversation now exists. */
  private sendHeldForStart(): void {
    for (const [clientId, held] of this.heldForStart) {
      const made = this.store.created.get(clientId);
      if (!made) continue;
      this.heldForStart.delete(clientId);
      for (const m of held) this.outbox.send(made, m.text, m.files);
    }
  }

  /** Ask: a message with no topic. The server routes it; the pane follows it to where it went. */
  ask(text: string): void {
    this.showPending(this.outbox.route(text));
  }

  private showPending(clientId: string): void {
    this.convId = `new:${clientId}`;
    this.convHeld = false;
    if (this.pane !== "conv") this.convBack = this.pane;
    this.pane = "conv";
    this.scroll = { pane: "conv", block: "end" };
    this.redraw();
  }

  /** Sends what is in the message box of the open conversation. */
  /** Whether the box has something to send: text or an uploaded file, and no file still uploading. */
  canSend(box: string, text: string): boolean {
    return this.attaching.settled(box) && (!!text.trim() || this.attaching.ready(box).length > 0);
  }

  sendFromBox(text: string): void {
    const id = this.convId;
    if (!id || !this.canSend(id, text)) return;
    const files = this.attaching.ready(id);
    this.attaching.clear(id);
    this.wantBottom = true;
    const key = String(this.nextHeld++);
    const box = this.boxesOf(id).at(-1)!;
    const typed = text.trim();
    const after = this.dictations.after(this.boxesOf(id), () => {
      this.held = this.held.filter((h) => h.key !== key);
      this.sendInto(box, typed, files);
    });
    if (after !== null) {
      // Its dictations are still being transcribed: they were sent first, so this waits and goes after them.
      this.held = [...this.held, { after, box, key, text: typed }];
      this.store.setDraft(id, "");
      this.say("Sent after the dictated words, once Claub has them.");
      this.redraw();
    } else if (id.startsWith("draft:")) {
      const topicId = id.slice(6);
      const own = this.takeDraftOwn(id);
      this.store.setDraft(id, "");
      this.showPending(this.outbox.startConversation(topicId, text.trim(), own, files));
    } else {
      this.outbox.send(id, text.trim(), files);
      this.store.setDraft(id, "");
      this.convHeld = false;
      this.scroll = { pane: "conv", block: "end" };
      this.redraw();
    }
  }

  /** The open conversation is on screen: move its read mark to the newest message shown. */
  sawConversation(): void {
    const id = this.convId;
    if (!id || id.includes(":") || this.noAutoRead.has(id)) return;
    if (document.visibilityState !== "visible" || !document.hasFocus()) return;
    const list = this.store.messages.get(id);
    const newest = list?.[list.length - 1];
    const conv = this.conversation();
    if (newest && conv && conv.last_message?.id === newest.id && conv.read_through !== newest.id) this.outbox.markRead(id, newest.id);
  }

  pathOf(topicId: string | null): PathSegment[] {
    return topicId ? this.tree.path(topicId) : [];
  }
}
