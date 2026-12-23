// The pickers (Telescope in his editor): type to filter, Ctrl-n / Ctrl-p or the arrows to move,
// Enter to open, Esc to cancel. The same box is the Search screen: its tabs are the ways to find.
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { PathSegment, Pin, TopicColor } from "@protocol";
import { KEYMAP, showKeys } from "../keys/keymap.ts";
import { ago, fuzzy } from "../model/fmt.ts";
import { conversationMark, type MarkInfo } from "../model/tree.ts";
import type { App, PickerMode } from "./app.ts";
import { useApp } from "./hooks.ts";
import { snippetParts } from "./markdown.ts";
import { Guides, MarkGlyph, NOTIFY_WORDS, PALETTE, PathText, Swatch } from "./parts.tsx";

interface Item {
  key: string;
  title: string;
  /** Positions in the title that matched. */
  at?: number[];
  path?: PathSegment[];
  meta?: string;
  mark?: MarkInfo["mark"];
  snippet?: string;
  keys?: string;
  dim?: boolean;
  run: () => void;
  pin?: Pin;
  /** Drawn as a tree row: indented with guide lines (the topic pickers while nothing is typed). */
  guides?: (TopicColor | null)[];
  color?: TopicColor | null;
  swatch?: TopicColor | null;
  /** Is the current value (a colour, a notify level). */
  on?: boolean;
  /** The Home tab its topic is in: one in another tab than the open one is listed after the rest, dimmer. */
  tab?: string;
  /** Ctrl-Enter: the other way to open it (a topic's row in the tree, where Enter starts a conversation). */
  alt?: () => void;
  /** In another Home tab than the open one (set by [byTab]). */
  elsewhere?: boolean;
}

interface Spec {
  title: string;
  placeholder: string;
  /** Items for a query, already filtered and in order; a promise when the server is asked. */
  items: (query: string) => Item[] | Promise<Item[]>;
  empty: string;
}

const TABS: { mode: PickerMode; label: string }[] = [
  { mode: "topics", label: "Topics" }, { mode: "live", label: "Live" }, { mode: "conversations", label: "All conversations" },
  { mode: "said", label: "What was said" }, { mode: "recent", label: "Recent" },
];

function rank<T extends { title: string; path?: PathSegment[]; guides?: unknown }>(query: string, items: T[]): (T & { at?: number[] })[] {
  if (!query.trim()) return items;
  items = items.map((item) => (item.guides ? { ...item, guides: undefined } : item)); // a match is listed flat, with its path
  const scored: { item: T & { at?: number[] }; score: number }[] = [];
  for (const item of items) {
    const onTitle = fuzzy(query, item.title);
    const onPath = item.path ? fuzzy(query, item.path.map((s) => s.title).join(" › ") + " " + item.title) : null;
    if (onTitle) scored.push({ item: { ...item, at: onTitle.at }, score: onTitle.score + 4 });
    else if (onPath) scored.push({ item, score: onPath.score });
  }
  return scored.sort((a, b) => b.score - a.score).map((s) => s.item);
}

/** What the open Home tab has first, in its order; each other tab's after it, in the tabs' order, marked as
 * elsewhere (Alan, 2026-12-19). */
function byTab<T extends { tab?: string }>(tabs: string[], open: string, items: T[]): (T & { elsewhere?: boolean })[] {
  const here = items.filter((i) => i.tab === undefined || i.tab === open);
  if (here.length === items.length) return items;
  const rest = tabs.filter((t) => t !== open).flatMap((t) => items.filter((i) => i.tab === t));
  return [...here, ...rest.map((i) => ({ ...i, elsewhere: true }))];
}

function spec(app: App, mode: PickerMode, subject: string | undefined): Spec {
  const store = app.store, tree = app.tree, now = store.serverNow();
  const convItem = (c: NonNullable<ReturnType<App["conversation"]>>): Item => ({
    key: c.id, title: c.title, path: c.topic_path, meta: ago(c.last_activity_at, now), mark: conversationMark(c).mark,
    dim: c.closed || !c.live, run: () => app.openConversation(c.id), tab: tree.modeOf(c.topic_id),
  });
  /** Every topic, in the tree's own order; with nothing typed it is drawn as the tree (indented, guide lines in each ancestor's colour). */
  const topicItems = (run: (id: string) => void, skip: (id: string) => boolean = () => false): Item[] =>
    tree.ordered(true).filter(({ topic }) => !skip(topic.id)).map(({ topic: t }) => {
      const path = tree.path(t.id);
      return {
        key: t.id, title: t.title, path: path.slice(0, -1), mark: tree.mark(t.id).mark, guides: path.slice(0, -1).map((s) => s.color),
        color: tree.color(t), tab: tree.modeOf(t.id),
        dim: t.state === "closed", meta: t.state === "closed" ? "closed" : undefined, run: () => run(t.id),
      };
    });
  switch (mode) {
    case "topics":
      // Enter starts a conversation in it (Alan, 2026-12-19); Ctrl-Enter, or Enter on a closed one, goes to its row.
      return { title: "Topics", placeholder: "Find a topic; Enter starts a conversation in it", empty: "No topic matches.",
        items: (q) => rank(q, topicItems((id) => app.goToTopic(id)).map((item) => item.dim ? item
          : { ...item, run: () => app.draftConversation(item.key), alt: item.run })) };
    case "live":
      return { title: "Live conversations", placeholder: "Find among live conversations", empty: "No live conversation matches.",
        items: (q) => rank(q, [...store.conversations.values()].filter((c) => c.live).sort((a, b) => b.last_activity_at - a.last_activity_at).map(convItem)) };
    case "conversations":
      return { title: "All conversations", placeholder: "Find any conversation by title, closed and old ones too", empty: "No conversation has that in its title.",
        items: async (q) => (await app.requests.findConversations(q.trim())).map(convItem) };
    case "said": case "here":
      return {
        title: mode === "here" ? "In this conversation" : "What was said", placeholder: mode === "here" ? "Search inside this conversation" : "Search what was said, across all topics",
        empty: "Nothing said matches.",
        items: async (q) => {
          if (q.trim().length < 2) return [];
          const hits = await app.requests.search(q.trim(), mode === "here" ? app.convId ?? undefined : undefined);
          return hits.filter((h) => h.conversation_id && h.message_id).map((h) => ({
            key: h.message_id!, title: h.title ?? "", path: tree.path(h.topic_id), snippet: h.snippet, tab: tree.modeOf(h.topic_id),
            meta: `${h.role === "user" ? "you" : h.role ?? ""}${h.at ? " · " + ago(h.at, now) : ""}`,
            run: () => app.openConversation(h.conversation_id!, { messageId: h.message_id! }),
          }));
        },
      };
    case "recent":
      return { title: "Recent", placeholder: "Recently opened conversations", empty: "Nothing opened on this device yet.",
        items: (q) => rank(q, app.saved.recents.map((id) => store.conversations.get(id)).filter((c) => !!c).map((c) => convItem(c!))) };
    case "help": case "pane-keys": {
      const pane = app.pane;
      const only = mode === "pane-keys"
        ? (id: string) => pane === "conv" ? !/fold|^topic-(up|down)|show-closed|^parent$|^screen-|^scroll-|^open$/.test(id) : !/mine|^stop$|find-here/.test(id)
        : () => true;
      return {
        title: mode === "help" ? "Every key" : `Keys for the ${pane === "conv" ? "conversation" : pane === "topic" ? "topic" : "Home"} pane`,
        placeholder: "Find a key or an action; Enter runs it", empty: "No such key.",
        items: (q) => rank(q, KEYMAP.filter((d) => only(d.id) && app.offers(d.id)).map((d) => ({
          key: d.id, title: d.label, meta: d.section, keys: d.keys.map(showKeys).join("  or  "),
          run: () => setTimeout(() => app.act(d.id), 0),
        }))),
      };
    }
    case "pins":
      return {
        title: "Pins", placeholder: "Enter opens · Alt-k / Alt-j moves · Ctrl-x removes", empty: "Nothing is pinned. Space h a pins the row under the cursor.",
        items: (q) => rank(q, store.pins.map((pin, i): Item | null => {
          if (pin.kind === "topic") {
            const t = store.topics.get(pin.id);
            return t ? { key: pin.id, title: t.title, path: tree.path(t.id).slice(0, -1), keys: i < 4 ? `Space h ${i + 1}` : "", meta: "topic", pin, run: () => app.goToTopic(t.id) } : null;
          }
          const c = store.conversations.get(pin.id);
          return c ? { ...convItem(c), keys: i < 4 ? `Space h ${i + 1}` : "", meta: "conversation", pin } : null;
        }).filter((x): x is Item => x !== null)),
      };
    case "move-conversation": {
      const conv = store.conversations.get(subject ?? "");
      return { title: `Move “${conv?.title ?? ""}” to`, placeholder: "Pick a topic", empty: "No topic matches.",
        items: (q) => rank(q, topicItems((id) => app.run(async () => {
          const restart = await app.requests.moveConversation(subject!, id);
          app.say(`Moved to ${store.topics.get(id)?.title ?? "the topic"}.${restart ? " Its process restarts at the next turn." : ""}`);
        }), (id) => store.topics.get(id)?.state === "closed")).map((item) => (item.key === conv?.topic_id ? { ...item, on: true, meta: "here now", run: () => undefined } : item)) };
    }
    case "move-topic": {
      const t = store.topics.get(subject ?? "");
      const below = (id: string): boolean => tree.chain(id).some((x) => x.id === subject);
      const move = (parent: string) => app.run(async () => {
        const r = await app.requests.moveTopic(subject!, parent, null);
        const words = [r.restarts ? `${r.restarts} live conversation${r.restarts > 1 ? "s" : ""} restart${r.restarts > 1 ? "" : "s"} at the next turn` : "",
          r.fresh ? `${r.fresh} start${r.fresh > 1 ? "" : "s"} a fresh session` : ""].filter(Boolean);
        app.say(`Moved.${words.length ? " " + words.join("; ") + "." : ""}`);
        app.reveal(subject!);
      });
      const root = tree.root;
      const top: Item[] = root && app.can("top_level") && t?.parent_id !== root.id
        ? [{ key: root.id, title: "Top level", meta: "no parent", run: () => move(root.id) }] : [];
      return { title: `Move “${t?.title ?? ""}” under`, placeholder: "Pick the new parent", empty: "No topic matches.",
        items: (q) => rank(q, [...top, ...topicItems(move, (id) => below(id) || store.topics.get(id)?.state === "closed")
          .map((item) => (item.key === t?.parent_id ? { ...item, on: true, meta: "its parent now", run: () => undefined } : item))]) };
    }
    case "color": {
      const t = store.topics.get(subject ?? "");
      const own = typeof t?.settings.color === "string" ? t.settings.color : null;
      const now = t ? tree.color(t) : null;
      const set = (value: TopicColor | null) => app.run(() => app.requests.patchTopic(subject!, { settings: { color: value } }));
      const inherit: Item[] = own && t && !tree.isTopLevel(t) ? [{ key: "-", title: "Inherit from the parent", meta: "clears its own", run: () => set(null) }] : [];
      return { title: `Colour of “${t?.title ?? ""}”`, placeholder: "Pick a colour", empty: "No colour by that name.",
        items: (q) => rank(q, [...inherit, ...PALETTE.map((c): Item => ({ key: c, title: c, swatch: c, on: c === now, meta: c === own ? "its own" : c === now ? "inherited" : undefined, run: () => set(c) }))]) };
    }
    case "notify": {
      const t = store.topics.get(subject ?? "");
      const own = t?.settings.notify ?? null;
      const now = t?.resolved.notify?.value ?? "all";
      const set = (value: string | null) => app.run(() => app.requests.patchTopic(subject!, { settings: { notify: value } }));
      const inherit: Item[] = own !== null ? [{ key: "-", title: "Inherit", meta: "clears its own", run: () => set(null) }] : [];
      return { title: `Notify for “${t?.title ?? ""}”`, placeholder: "Pick what pushes a notification", empty: "",
        items: (q) => rank(q, [...inherit, ...(["all", "needs_you", "none"] as const).map((v): Item => ({
          key: v, title: NOTIFY_WORDS[v], on: v === now, meta: v === own ? "its own" : v === now ? "inherited" : undefined, run: () => set(v),
        }))]) };
    }
  }
}

function Title(props: { text: string; at?: number[] }) {
  if (!props.at?.length) return <>{props.text}</>;
  const hit = new Set(props.at);
  return <>{[...props.text].map((ch, i) => (hit.has(i) ? <b>{ch}</b> : ch))}</>;
}

export function Picker(props: { mode: PickerMode; subject?: string }) {
  const app = useApp();
  const { mode, subject } = props;
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const [items, setItems] = useState<Item[]>([]);
  const [busy, setBusy] = useState(false);
  const list = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const sp = useMemo(() => spec(app, mode, subject), [mode, subject, app.store.version]);
  const tabbed = TABS.some((t) => t.mode === mode);
  const open = app.mode(), tabs = app.tree.modes();
  const tabName = (tab: string | undefined) => (tab && app.tree.systemTopic(tab)?.title) || "Agents";

  useEffect(() => {
    let live = true;
    const result = sp.items(query);
    if (Array.isArray(result)) {
      setItems(byTab(tabs, open, result));
      setBusy(false);
      return;
    }
    setBusy(true);
    const timer = setTimeout(() => {
      result.then((found) => {
        if (!live) return;
        setItems(byTab(tabs, open, found));
        setBusy(false);
      }).catch(() => {
        if (!live) return;
        setItems([]);
        setBusy(false);
      });
    }, 120);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [query, mode, subject, mode === "pins" || mode === "live" ? app.store.version : 0]);
  useEffect(() => setIndex(0), [query, mode]);
  useLayoutEffect(() => input.current?.focus(), [mode]); // at once: what is typed next belongs to the picker
  useEffect(() => {
    list.current?.querySelector(".pick.on")?.scrollIntoView({ block: "nearest" });
  }, [index, items]);

  // On a phone the tabs scroll sideways: the open one is brought into view.
  const tabList = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    tabList.current?.querySelector(".on")?.scrollIntoView({ block: "nearest", inline: "center" });
  }, [mode]);

  const at = Math.min(index, Math.max(0, items.length - 1));
  const choose = (item: Item | undefined, alt = false) => {
    if (!item) return;
    app.overlay = null;
    (alt && item.alt ? item.alt : item.run)();
    app.redraw();
  };
  const movePin = (delta: number, item: Item | undefined = items[at]) => {
    if (!item?.pin) return;
    const pins = [...app.store.pins];
    const from = pins.findIndex((p) => p.id === item.pin!.id);
    const to = from + delta;
    if (from < 0 || to < 0 || to >= pins.length) return;
    [pins[from], pins[to]] = [pins[to], pins[from]];
    setIndex((n) => n + delta);
    app.run(() => app.requests.putPins(pins));
  };
  const removePin = (item: Item | undefined) => {
    if (item?.pin) app.run(() => app.requests.putPins(app.store.pins.filter((p) => p.id !== item.pin!.id)));
  };
  const tab = (step: number) => {
    const i = TABS.findIndex((t) => t.mode === mode);
    if (i >= 0) app.pick(TABS[(i + step + TABS.length) % TABS.length].mode);
  };

  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="picker" role="dialog" aria-label={sp.title}>
        {tabbed ? (
          <div class="tabs" role="tablist" ref={tabList}>
            {TABS.map((t) => <button role="tab" aria-selected={t.mode === mode} class={t.mode === mode ? "on" : ""} onClick={() => app.pick(t.mode)}>{t.label}</button>)}
          </div>
        ) : <div class="pickertitle">{sp.title}</div>}
        <div class="prompt">
          <span class="caret">›</span>
          <input
            ref={input} value={query} placeholder={sp.placeholder} spellcheck={false} autocomplete="off" aria-label={sp.title}
            onInput={(e) => setQuery((e.target as HTMLInputElement).value)}
            onKeyDown={(e) => {
              const ctrl = e.ctrlKey && !e.metaKey;
              if (e.key === "Escape" || (ctrl && e.key === "[")) { e.preventDefault(); e.stopPropagation(); app.closeOverlay(); }
              else if (e.key === "ArrowDown" || (ctrl && e.key === "n")) { e.preventDefault(); setIndex(Math.min(items.length - 1, at + 1)); }
              else if (e.key === "ArrowUp" || (ctrl && e.key === "p")) { e.preventDefault(); setIndex(Math.max(0, at - 1)); }
              else if (e.key === "Enter") { e.preventDefault(); choose(items[at], ctrl); }
              else if (e.key === "Tab" && tabbed) { e.preventDefault(); tab(e.shiftKey ? -1 : 1); }
              else if (mode === "pins" && e.altKey && (e.code === "KeyJ" || e.code === "KeyK")) { e.preventDefault(); movePin(e.code === "KeyJ" ? 1 : -1); }
              else if (mode === "pins" && ctrl && e.key === "x") { e.preventDefault(); removePin(items[at]); }
            }}
          />
          <span class="meta">{busy ? "…" : `${items.length ? at + 1 : 0}/${items.length}`}</span>
          {!app.wide && <button class="pill pickerclose" onClick={() => app.closeOverlay()}>Close</button>}
        </div>
        <div class="results" ref={list} role="listbox">
          {items.length === 0 && !busy && <div class="empty">{(mode === "said" || mode === "here") && query.trim().length < 2 ? "Type two letters or more." : sp.empty}</div>}
          {items.slice(0, 200).map((item, i) => [
            item.elsewhere && (!items[i - 1]?.elsewhere || items[i - 1].tab !== item.tab)
              && <div key={`-tab:${item.tab}`} class="picksection">{tabName(item.tab)}</div>,
            <div key={item.key} class={"pick" + (i === at ? " on" : "") + (item.dim ? " dim" : "") + (item.elsewhere ? " elsewhere" : "")} role="option" aria-selected={i === at}
              onMouseMove={() => i !== at && setIndex(i)} onClick={() => choose(item)}>
              <span class="lead">{item.mark && <MarkGlyph mark={item.mark} />}</span>
              {item.guides && <Guides guides={item.guides} />}
              {item.swatch && <Swatch color={item.swatch} />}
              <div class="lines">
                <div class="line1">
                  <span class={"title" + (item.on ? " on" : "")}>
                    <Title text={item.title} at={item.at} />{item.on && " ✓"}
                  </span>
                  {item.path && item.path.length > 0 && !item.guides && <PathText path={item.path} />}
                </div>
                {item.snippet && <div class="snippet">{snippetParts(item.snippet).map((p) => (p.hit ? <mark>{p.text}</mark> : p.text))}</div>}
              </div>
              {item.keys && <kbd>{item.keys}</kbd>}
              {item.meta && <span class="meta">{item.meta}</span>}
              {item.pin && (
                <span class="pinops">
                  <button title="Move up (Alt-k)" onClick={(e) => { e.stopPropagation(); setIndex(i); movePin(-1, item); }}>↑</button>
                  <button title="Move down (Alt-j)" onClick={(e) => { e.stopPropagation(); setIndex(i); movePin(1, item); }}>↓</button>
                  <button title="Remove (Ctrl-x)" onClick={(e) => { e.stopPropagation(); removePin(item); }}>×</button>
                </span>
              )}
            </div>,
          ])}
        </div>
        <div class="pickerfoot meta">
          <span>Ctrl-n / Ctrl-p move</span><span>{mode === "topics" ? "Enter starts a conversation · Ctrl-Enter goes to it" : "Enter opens"}</span>{tabbed && <span>Tab switches</span>}<span>Esc cancels</span>
        </div>
      </div>
    </div>
  );
}
