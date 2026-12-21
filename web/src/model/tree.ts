// The tree as the screens need it: children in order, each topic's colour, the strongest mark
// below a topic, and the rows of Home and of a Topic. Pure functions of the store's contents.
import { decode, type Conversation, type PathSegment, type Pin, type Reminder, type Schedule, type Settings, type Topic, type TopicColor } from "@protocol";

export type Mark = "needs_you" | "running" | "unread" | "waiting" | "none";

export interface MarkInfo {
  mark: Mark;
  /** Conversations (not messages) for needs_you and unread; 0 otherwise. */
  count: number;
  /** For waiting: when it is due. */
  at: number | null;
  queued?: boolean;
}

export interface Data {
  topics: Map<string, Topic>;
  conversations: Map<string, Conversation>;
  reminders: Map<string, Reminder>;
  schedules: Map<string, Schedule>;
  pins: Pin[];
  /** The instance settings, for Home's tab order (2.45); absent in tests that need none. */
  settings?: Settings | null;
}

export class Tree {
  /** The container of the top-level topics: never drawn as a row, holds no conversations. */
  root: Topic | null = null;
  private kids = new Map<string, Topic[]>();
  private convs = new Map<string, Conversation[]>();
  private rollup = new Map<string, MarkInfo>();
  data: Data;

  constructor(data: Data) {
    this.data = data;
    for (const t of data.topics.values()) {
      if (t.root) this.root = t;
      else if (t.parent_id !== null) {
        const list = this.kids.get(t.parent_id);
        if (list) list.push(t);
        else this.kids.set(t.parent_id, [t]);
      }
    }
    for (const list of this.kids.values()) list.sort((a, b) => a.position - b.position || a.title.localeCompare(b.title));
    for (const c of data.conversations.values()) {
      const list = this.convs.get(c.topic_id);
      if (list) list.push(c);
      else this.convs.set(c.topic_id, [c]);
    }
    for (const list of this.convs.values()) list.sort((a, b) => b.last_activity_at - a.last_activity_at);
  }

  topic(id: string | null | undefined): Topic | undefined {
    return id ? this.data.topics.get(id) : undefined;
  }

  children(id: string, withClosed = true): Topic[] {
    const all = this.kids.get(id) ?? [];
    return withClosed ? all : all.filter((t) => t.state !== "closed");
  }

  /**
   * Where a topic dropped on a sibling goes: the `before_id` of the move (null: last), or undefined
   * when the drop changes nothing or the two are not siblings. *after* is a drop on the lower half.
   */
  dropBefore(movedId: string, targetId: string, after: boolean): string | null | undefined {
    const moved = this.topic(movedId), target = this.topic(targetId);
    if (!moved || !target || moved.id === target.id || !moved.parent_id || moved.parent_id !== target.parent_id) return undefined;
    const all = this.children(moved.parent_id);
    const rest = all.filter((t) => t.id !== moved.id);
    const before = after ? (rest[rest.findIndex((t) => t.id === target.id) + 1]?.id ?? null) : target.id;
    const now = all[all.findIndex((t) => t.id === moved.id) + 1]?.id ?? null;
    return before === now ? undefined : before;
  }

  /** Every conversation held for a topic, newest activity first. */
  conversationsOf(id: string): Conversation[] {
    return this.convs.get(id) ?? [];
  }

  liveConversations(id: string): Conversation[] {
    return this.conversationsOf(id).filter((c) => c.live);
  }

  /** From the top-level topic down to this one (empty for the root). */
  chain(id: string): Topic[] {
    const out: Topic[] = [];
    for (let t = this.topic(id), guard = 0; t && !t.root && guard < 64; t = this.topic(t.parent_id), guard++) out.unshift(t);
    return out;
  }

  /** Every topic but the root, in the tree's order (depth first, siblings by position), with its depth. */
  ordered(withClosed = true): { topic: Topic; depth: number }[] {
    const out: { topic: Topic; depth: number }[] = [];
    const visit = (id: string, depth: number) => {
      for (const t of this.children(id, withClosed)) {
        out.push({ topic: t, depth });
        visit(t.id, depth + 1);
      }
    };
    if (this.root) visit(this.root.id, 0);
    return out;
  }

  /** What a breadcrumb shows: the chain, but below a machine's top-level topic it starts under it (its tab names the machine). */
  path(id: string): PathSegment[] {
    const chain = this.chain(id);
    const shown = chain.length > 1 && chain[0].machine ? chain.slice(1) : chain;
    return shown.map((t) => ({ id: t.id, title: t.title, color: this.color(t) }));
  }

  depth(id: string): number {
    return Math.max(0, this.chain(id).length - 1);
  }

  /** The topic's colour after inheritance; null (none) and `unknown` (a newer name) draw neutral. */
  color(t: Topic | undefined): TopicColor | null {
    const value = t?.resolved.color?.value;
    return typeof value === "string" ? decode("TopicColor", value) : null;
  }

  isRoot(t: Topic): boolean {
    return t.root;
  }

  isTopLevel(t: Topic): boolean {
    return this.root !== null && t.parent_id === this.root.id;
  }

  /** The strongest mark among live conversations in the topic's subtree. */
  mark(id: string): MarkInfo {
    const have = this.rollup.get(id);
    if (have) return have;
    let needs = 0, running = 0, unread = 0;
    let at: number | null = null;
    const visit = (tid: string) => {
      for (const c of this.liveConversations(tid)) {
        if (c.bucket === "needs_you") needs++;
        else if (c.bucket === "running") running++;
        else if (c.attention === "unread") unread++;
        else if (c.bucket === "waiting" && c.pending) at = at === null ? c.pending.at : Math.min(at, c.pending.at);
      }
      for (const child of this.children(tid, false)) visit(child.id);
    };
    visit(id);
    const info: MarkInfo = needs ? { mark: "needs_you", count: needs, at: null }
      : running ? { mark: "running", count: 0, at: null }
      : unread ? { mark: "unread", count: unread, at: null }
      : at !== null ? { mark: "waiting", count: 0, at }
      : { mark: "none", count: 0, at: null };
    this.rollup.set(id, info);
    return info;
  }

  closedCount(mode?: Mode): number {
    let n = 0;
    for (const t of this.data.topics.values()) if (t.state === "closed" && !t.root && (!mode || this.modeOf(t.id) === mode)) n++;
    return n;
  }

  // ------------------------------------------------------------ machines (2.15; the "system" tab since 2.8)

  /** The machines' top-level topics (`machine` set; the server's claub.yaml makes them), in sibling order. */
  machineTopics(): Topic[] {
    if (!this.root) return [];
    return this.children(this.root.id).filter((t) => !!t.machine);
  }

  /** Whether Home has machine tabs: the instance has at least one machine. */
  hasSystem(): boolean {
    return this.machineTopics().length > 0;
  }

  /** Home's tabs, left to right: in the order Alan set (`Settings.tab_order`, 2.45, the same on every client), else
   * the agents, then each machine's (in its top-level topic's sibling order). */
  modes(): Mode[] {
    return orderModes(["agents", ...this.machineTopics().map((t) => t.machine!)], this.data.settings?.tab_order ?? []);
  }

  /** A machine tab's topic: the machine's top-level topic, which the tab is (named after it, its children the tab's
   * top level). Undefined for the agents' tab or a machine the instance no longer has. */
  systemTopic(mode: Mode): Topic | undefined {
    return mode === "agents" ? undefined : this.machineTopics().find((t) => t.machine === mode);
  }

  /** Which tab a topic is shown in: its machine's for a machine's top-level topic and everything below it. */
  modeOf(topicId: string | null | undefined): Mode {
    return this.topic(topicId)?.machine ?? "agents";
  }
}

/** Home's tabs: "agents" (the regular agents) or a machine's name (`Topic.machine`), one tab per machine. */
export type Mode = string;

/** *modes* in *order* (`Settings.tab_order`): the ones it places in its order, then any it does not (a new machine) in
 * their own order after them, as the Android app's `orderTabs` does. An id no tab has is ignored. */
export function orderModes(modes: Mode[], order: readonly string[]): Mode[] {
  if (order.length === 0) return modes;
  const rank = new Map(order.map((id, i) => [id, i]));
  return modes.map((m, i) => ({ m, i })).sort((a, b) =>
    (rank.get(a.m) ?? Infinity) - (rank.get(b.m) ?? Infinity) || a.i - b.i).map((x) => x.m);
}

/** *modes* with *mode* moved *step* places (-1 left, +1 right), as the whole order to save; unchanged at an end. */
export function movedMode(modes: Mode[], mode: Mode, step: number): Mode[] {
  const at = modes.indexOf(mode), to = at + step;
  if (at < 0 || to < 0 || to >= modes.length) return modes;
  const out = [...modes];
  out.splice(at, 1);
  out.splice(to, 0, mode);
  return out;
}

/** What the tab of a mode shows: how many need Alan, whether any is unread, and whether an agent works there
 * (the running spinner after its label, like the Android tab bar; Alan, 2026-12-21). */
export function modeBadge(tree: Tree, mode: Mode): { needs: number; unread: boolean; running: boolean } {
  let needs = 0, unread = false, running = false;
  for (const c of tree.data.conversations.values()) {
    if (!c.live || tree.modeOf(c.topic_id) !== mode) continue;
    if (isWorking(c)) running = true;
    if (c.bucket === "needs_you") needs++;
    else if (c.attention === "unread") unread = true;
  }
  return { needs, unread, running };
}

export function conversationMark(c: Conversation): MarkInfo {
  // The server's bucket decides: a reply posted while the conversation still works leaves it running (2026-12-12).
  if (c.bucket === "needs_you" || (c.attention === "needs_you" && !isWorking(c))) return { mark: "needs_you", count: 0, at: null };
  if (c.run !== "idle" || c.background_tasks?.length) return { mark: "running", count: 0, at: null, queued: c.run === "queued" };
  if (c.attention === "unread") return { mark: "unread", count: 0, at: null };
  if (c.pending) return { mark: "waiting", count: 0, at: c.pending.at };
  return { mark: "none", count: 0, at: null };
}

// ------------------------------------------------------------ folding

/** A topic's fold: what Alan set on this device, else folded unless something below needs him or runs. */
export function isFolded(tree: Tree, id: string, folds: Record<string, boolean>): boolean {
  if (id in folds) return folds[id];
  const m = tree.mark(id).mark;
  return !(m === "needs_you" || m === "running");
}

// ------------------------------------------------------------ rows

export type Row =
  | { key: string; kind: "header"; label: string; count: number | null }
  | { key: string; kind: "pin"; index: number; pin: Pin; title: string; trail: (TopicColor | null)[]; mark: MarkInfo }
  | { key: string; kind: "conv"; where: "recent" | "tree" | "list"; conv: Conversation; depth: number;
      guides: (TopicColor | null)[]; reminder: Reminder | null }
  | { key: string; kind: "topic"; where: "tree" | "list"; topic: Topic; depth: number; guides: (TopicColor | null)[];
      folded: boolean; foldable: boolean; mark: MarkInfo; color: TopicColor | null }
  | { key: string; kind: "schedule"; schedule: Schedule }
  | { key: string; kind: "action"; action: "new-topic" | "show-closed" | "older" | "trash" | "new-conversation" | "more-recent" | "fewer-recent"; label: string; depth: number;
      /** For a tree's "Show older": the topic whose conversations it reveals, and the guides of the rows above it. */
      topicId?: string; guides?: (TopicColor | null)[] };

export function focusable(row: Row): boolean {
  return row.kind !== "header";
}

export function rowTopicId(row: Row | undefined): string | null {
  if (!row) return null;
  if (row.kind === "topic") return row.topic.id;
  if (row.kind === "conv") return row.conv.topic_id;
  if (row.kind === "pin" && row.pin.kind === "topic") return row.pin.id;
  if (row.kind === "schedule") return row.schedule.topic_id;
  return null;
}

export function rowConversationId(row: Row | undefined): string | null {
  if (!row) return null;
  if (row.kind === "conv") return row.conv.id;
  if (row.kind === "pin" && row.pin.kind === "conversation") return row.pin.id;
  return null;
}

/** The open (not snoozed) reminder that a conversation carries, if any. */
export function openReminder(data: Data, conversationId: string): Reminder | null {
  for (const r of data.reminders.values()) if (r.conversation_id === conversationId && r.state === "open") return r;
  return null;
}

export function needsYou(data: Data): Conversation[] {
  return [...data.conversations.values()].filter((c) => c.live && c.bucket === "needs_you")
    .sort((a, b) => b.last_activity_at - a.last_activity_at);
}

/** How many conversations Recent lists besides those that need Alan or work (who are always in it). */
export const RECENT_N = 3;
/** How many more conversations each "Show more" under Recent adds (Alan, 2026-12-11: three more at a time). */
export const RECENT_STEP = 3;

/**
 * Whether the agent works in the conversation: a turn runs or waits, or something it started runs in the
 * background (2.12). Its bucket may still be needs_you (a reply waits for Alan), so this is not the bucket.
 */
export function isWorking(c: Conversation): boolean {
  return c.run !== "idle" || (c.background_tasks?.length ?? 0) > 0;
}

/**
 * Home's Recent: every live conversation that needs Alan or works, and the [RECENT_N] (plus [more]) most recent other live
 * ones, all newest first, so a conversation that only runs a long command sinks below one that just said
 * something (Alan, 2026-12-05: Running and Recent were one list). [inMode] narrows it to one half of Home.
 * [left] is how many other live ones it leaves out, for "Show more".
 */
export function recent(data: Data, inMode: (c: Conversation) => boolean = () => true, more = 0):
  { shown: Conversation[]; left: number } {
  // An ephemeral (2.32, a quick one in a topic made for them) or quiet (2.43, its topic's own app tells Alan)
  // conversation is never in Recent; its topic lists it.
  const live = [...data.conversations.values()].filter((c) => c.live && !c.ephemeral && !c.quiet && inMode(c))
    .sort((a, b) => b.last_activity_at - a.last_activity_at);
  const always = (c: Conversation) => c.bucket === "needs_you" || c.bucket === "running" || isWorking(c);
  const rest = live.filter((c) => !always(c));
  const others = new Set(rest.slice(0, RECENT_N + more));
  return { shown: live.filter((c) => always(c) || others.has(c)), left: rest.length - others.size };
}

/** Every live conversation that works, those that also need Alan included, newest first (`]r` and `[r` step through them). */
export function running(data: Data): Conversation[] {
  return [...data.conversations.values()].filter((c) => c.live && isWorking(c))
    .sort((a, b) => b.last_activity_at - a.last_activity_at);
}

// ------------------------------------------------------------ the tree's conversations

/** A topic with more live conversations than this lists only the recent ones in the tree; "Show older" has the rest. */
export const COMPACT_OVER = 5;
/** How recent a conversation of such a topic must be to stay in the tree without a mark: four hours. */
export const RECENT_S = 4 * 3600;
/** How many more conversations each "Show older" adds. */
export const OLDER_STEP = 5;

/** What the tree lists below a topic beyond its live conversations: how many more "Show older" revealed, and its paging. */
export interface TreeConversationOptions {
  /** The server's clock now (Unix seconds); without it nothing is left out as old. */
  now?: number;
  /** Per topic, how many conversations "Show older" has added. */
  reveal?: Record<string, number>;
  /** Per topic, whether the server has more pages of older conversations (absent: none asked for yet). */
  moreOlder?: Record<string, boolean>;
  /** The open conversation: it stays listed, however old. */
  open?: string | null;
}

/**
 * The conversations the tree lists below a topic, newest first, and the "Show older" entry after them.
 * A topic with at most [COMPACT_OVER] live conversations lists them all. One with more always lists those
 * that need Alan, run or wait to send, the pinned ones and the open one; unread ones and those active in
 * the last [RECENT_S] only fill it up to [COMPACT_OVER] rows, newest first. "Show older" then
 * adds [OLDER_STEP] at a time: the live ones left out, newest first, then the topic's older ones (not
 * live, not in the trash) as they are paged in. Its count is what is left, as far as the server counts.
 */
export function treeConversations(tree: Tree, topicId: string, opts: TreeConversationOptions):
  { shown: Conversation[]; older: { label: string; held: number; server: boolean } | null } {
  const all = tree.conversationsOf(topicId);
  const live = all.filter((c) => c.live);
  const recent = (c: Conversation) => opts.now === undefined || opts.now - c.last_activity_at < RECENT_S;
  const must = (c: Conversation) => {
    const m = conversationMark(c).mark;
    return c.id === opts.open || c.pinned || m === "needs_you" || m === "running" || m === "waiting";
  };
  const musts = live.filter(must);
  // The rest that is recent or unread fills the topic up to [COMPACT_OVER] rows, newest first (Alan, 2026-12-19).
  const room = Math.max(0, COMPACT_OVER - musts.length);
  const fill = new Set(live.filter((c) => !must(c) && (recent(c) || conversationMark(c).mark === "unread")).slice(0, room));
  const keep = (c: Conversation) => live.length <= COMPACT_OVER || must(c) || fill.has(c);
  const kept = live.filter(keep);
  const held = all.filter((c) => !c.live && c.trashed_at === null);
  const rest = [...live.filter((c) => !keep(c)), ...held];
  const n = Math.min(opts.reveal?.[topicId] ?? 0, rest.length);
  const revealed = rest.slice(0, n);
  const shown = [...kept, ...revealed].sort((a, b) => b.last_activity_at - a.last_activity_at);
  const t = tree.topic(topicId);
  // `older` counts what paging in can add (an older server leaves it out: then the entry is uncounted).
  const unpaged = t?.older === undefined ? null : Math.max(0, t.older - held.length);
  const more = opts.moreOlder?.[topicId];
  // Uncounted (an older server): the server is asked only once a page said there is more.
  const fromServer = more !== false && (unpaged === null ? more === true : unpaged > 0);
  const left = rest.length - n;
  if (left === 0 && !fromServer) return { shown, older: null };
  return { shown, older: { label: unpaged === null ? "Show older" : `Show older (${left + unpaged})`, held: left, server: fromServer } };
}

/**
 * A topic row and, when it is unfolded, what is below it: child topics first, then its conversations
 * ([treeConversations]) and their "Show older", each with one guide line per unfolded ancestor. The same
 * rows wherever a topic is drawn (Home's tree, the topic details' child topics), so an arrow always means
 * "expand here".
 */
function addTopic(
  tree: Tree, rows: Row[], t: Topic, depth: number, guides: (TopicColor | null)[], where: "tree" | "list",
  folded: (id: string) => boolean, showClosed: boolean, convOpts: TreeConversationOptions | null,
): void {
  if (t.state === "closed" && !showClosed) return;
  const kids = tree.children(t.id, showClosed);
  const convs = convOpts ? treeConversations(tree, t.id, convOpts) : { shown: tree.liveConversations(t.id), older: null };
  const foldable = kids.length + convs.shown.length > 0 || convs.older !== null;
  const isFoldedNow = !foldable || folded(t.id);
  const color = tree.color(t);
  rows.push({
    key: `t:${t.id}`, kind: "topic", where, topic: t, depth, guides, folded: isFoldedNow, foldable,
    mark: tree.mark(t.id), color,
  });
  if (isFoldedNow) return;
  const below = [...guides, color];
  for (const child of kids) addTopic(tree, rows, child, depth + 1, below, where, folded, showClosed, convOpts);
  for (const conv of convs.shown) rows.push({ key: `tc:${conv.id}`, kind: "conv", where: "tree", conv, depth: depth + 1, guides: below, reminder: null });
  if (convs.older) rows.push({ key: `a:older:${t.id}`, kind: "action", action: "older", label: convs.older.label, depth: depth + 1, topicId: t.id, guides: below });
}

export interface HomeOptions extends TreeConversationOptions {
  folds: Record<string, boolean>;
  showClosed: boolean;
  /** The server lets a client create top-level topics (`top_level`): Home offers "New topic". */
  topLevel?: boolean;
  /** Which half of Home (2.8). Without a system topic everything is in agents. */
  mode?: Mode;
  /** How many conversations "Show more" under Recent has added beyond the newest [RECENT_N]. */
  moreRecent?: number;
}

/** Home, top to bottom: Pinned, Recent (what needs Alan, what works and the last few others), Topics. A section with nothing in it is not there. */
export function homeRows(tree: Tree, opts: HomeOptions): Row[] {
  const data = tree.data;
  const rows: Row[] = [];
  const mode = opts.mode ?? "agents";
  const system = tree.systemTopic(mode);
  const here = (topicId: string) => tree.modeOf(topicId) === mode;
  const pins = data.pins.filter((p) => (p.kind === "topic" ? data.topics.has(p.id) && here(p.id)
    : data.conversations.has(p.id) && here(data.conversations.get(p.id)!.topic_id)));
  if (pins.length) {
    rows.push({ key: "h:pinned", kind: "header", label: "Pinned", count: null });
    pins.forEach((pin, index) => {
      if (pin.kind === "topic") {
        const t = data.topics.get(pin.id)!;
        rows.push({ key: `pin:${pin.id}`, kind: "pin", index, pin, title: t.title, trail: tree.path(t.id).map((s) => s.color), mark: tree.mark(t.id) });
      } else {
        const c = data.conversations.get(pin.id)!;
        rows.push({ key: `pin:${pin.id}`, kind: "pin", index, pin, title: c.title, trail: c.topic_path.map((s) => s.color), mark: conversationMark(c) });
      }
    });
  }
  const more = opts.moreRecent ?? 0;
  const recents = recent(data, (c) => here(c.topic_id), more);
  if (recents.shown.length) {
    rows.push({ key: "h:recent", kind: "header", label: "Recent", count: null });
    for (const conv of recents.shown) {
      // A working conversation's row says what runs; its reminder card waits until it stops.
      const reminder = conv.bucket === "needs_you" && !isWorking(conv) ? openReminder(data, conv.id) : null;
      rows.push({ key: `rec:${conv.id}`, kind: "conv", where: "recent", conv, depth: 0, guides: [], reminder });
    }
    // "Show more" adds [RECENT_STEP] older live ones at a time; "Show fewer" goes back to the newest few.
    if (recents.left > 0) rows.push({ key: "a:more-recent", kind: "action", action: "more-recent", label: `Show more (${recents.left})`, depth: 0 });
    if (more > 0) rows.push({ key: "a:fewer-recent", kind: "action", action: "fewer-recent", label: "Show fewer", depth: 0 });
  }
  const folded = (id: string) => isFolded(tree, id, opts.folds);
  if (system) {
    // The system topic is the mode itself: its children are the tree's top level, its own conversations follow.
    rows.push({ key: "h:topics", kind: "header", label: "Topics", count: null });
    for (const t of tree.children(system.id, opts.showClosed)) addTopic(tree, rows, t, 0, [], "tree", folded, opts.showClosed, opts);
    const own = treeConversations(tree, system.id, opts);
    if (own.shown.length || own.older) {
      rows.push({ key: "h:conversations", kind: "header", label: "Conversations", count: null });
      for (const conv of own.shown) rows.push({ key: `c:${conv.id}`, kind: "conv", where: "list", conv, depth: 0, guides: [], reminder: null });
      if (own.older) rows.push({ key: `a:older:${system.id}`, kind: "action", action: "older", label: own.older.label, depth: 0, topicId: system.id, guides: [] });
    }
    rows.push({ key: "a:new-topic", kind: "action", action: "new-topic", label: "New topic", depth: 0 });
  } else {
    // Agents: the root's children but the machines'.
    rows.push({ key: "h:topics", kind: "header", label: "Topics", count: null });
    const root = tree.root;
    if (root) {
      for (const t of tree.children(root.id, opts.showClosed)) {
        if (!t.machine) addTopic(tree, rows, t, 0, [], "tree", folded, opts.showClosed, opts);
      }
    }
    if (opts.topLevel) rows.push({ key: "a:new-topic", kind: "action", action: "new-topic", label: "New topic", depth: 0 });
  }
  const closed = tree.closedCount(tree.hasSystem() ? mode : undefined);
  if (closed) rows.push({ key: "a:show-closed", kind: "action", action: "show-closed", label: opts.showClosed ? `Hide closed (${closed})` : `Show closed (${closed})`, depth: 0 });
  return rows;
}

export interface TopicOptions {
  showClosed: boolean;
  /** What is unfolded in this list (this device's); everything starts folded here. */
  folds: Record<string, boolean>;
  /** "Older…" was opened: conversations that are no longer live are listed too. */
  older: boolean;
  /** More pages of older conversations remain. */
  moreOlder: boolean;
  /** "Trash (N)" was opened: the conversations in the topic's trash are listed at the end. */
  trash?: boolean;
  moreTrash?: boolean;
}

/** The topic details: child topics (each unfolds in place, as in the tree), conversations (live first, then older), schedules. */
export function topicRows(tree: Tree, topicId: string, opts: TopicOptions): Row[] {
  const t = tree.topic(topicId);
  if (!t || t.root) return [];
  const rows: Row[] = [];
  const kids = tree.children(t.id, opts.showClosed);
  if (kids.length) {
    rows.push({ key: "h:topics", kind: "header", label: "Topics", count: null });
    for (const child of kids) addTopic(tree, rows, child, 0, [], "list", (id) => opts.folds[id] ?? true, opts.showClosed, null);
  }
  const all = tree.conversationsOf(t.id);
  const live = all.filter((c) => c.live);
  const older = opts.older ? all.filter((c) => !c.live && c.trashed_at === null) : [];
  rows.push({ key: "h:conversations", kind: "header", label: "Conversations", count: null });
  for (const conv of [...live, ...older]) rows.push({ key: `c:${conv.id}`, kind: "conv", where: "list", conv, depth: 0, guides: [], reminder: null });
  // `older` counts what paging in adds (an older server leaves it out: then the entry is always there, uncounted).
  const left = t.older === undefined ? null : Math.max(0, t.older - older.length);
  if ((!opts.older || opts.moreOlder) && left !== 0) {
    rows.push({ key: "a:older", kind: "action", action: "older", label: left === null ? "Older…" : `Older (${left})`, depth: 0 });
  }
  rows.push({ key: "a:new-conversation", kind: "action", action: "new-conversation", label: "New conversation", depth: 0 });
  // The trash, at the end of the list: counted like `older`, each row can be restored from its menu.
  const trashed = opts.trash ? all.filter((c) => c.trashed_at !== null) : [];
  if (trashed.length) {
    rows.push({ key: "h:trash", kind: "header", label: "Trash", count: null });
    for (const conv of trashed) rows.push({ key: `c:${conv.id}`, kind: "conv", where: "list", conv, depth: 0, guides: [], reminder: null });
  }
  const inTrash = Math.max(0, (t.trashed ?? 0) - trashed.length);
  if ((!opts.trash || opts.moreTrash) && inTrash > 0) {
    rows.push({ key: "a:trash", kind: "action", action: "trash", label: `Trash (${inTrash})`, depth: 0 });
  }
  const schedules = [...tree.data.schedules.values()].filter((s) => s.topic_id === t.id && (s.state === "active" || s.state === "paused"))
    .sort((a, b) => (a.next_fire_at ?? Infinity) - (b.next_fire_at ?? Infinity));
  if (schedules.length) {
    rows.push({ key: "h:schedules", kind: "header", label: "Schedules", count: null });
    for (const schedule of schedules) rows.push({ key: `s:${schedule.id}`, kind: "schedule", schedule });
  }
  return rows;
}
