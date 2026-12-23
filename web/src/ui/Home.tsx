// Home: Pinned, Recent, then the indented tree. One scroll.
import type { Row } from "../model/tree.ts";
import type { Topic } from "@protocol";
import { conversationMark, isWorking } from "../model/tree.ts";
import { ago, due, elapsed, longestWord } from "../model/fmt.ts";
import { providerUsageViews, untilText } from "../model/usage.ts";
import { backgroundLine, backgroundTasks, ranFor, taskKind } from "../model/background.ts";
import type { Conversation } from "@protocol";
import type { App } from "./app.ts";
import { useApp, useTick } from "./hooks.ts";
import { dismissPushOffer, enablePush, pushOffered } from "../push.ts";
import { useState } from "preact/hooks";
import { Chevron, Lock, Pin, Plus, Search, Sliders, Compose, ModelMark, ProviderMark, hasProviderMark } from "./icons.tsx";
import { DeployChip, FilterLine, Guides, IconButton, MarkCell, MarkGlyph, PathText, RowShell, SectionLabel, Glyph, glyphOf, MachineIcon, Trail, numbering, tint, type Numbering, type RowDrag } from "./parts.tsx";

export function topicMenu(app: App, e: MouseEvent, topicId: string): void {
  const t = app.store.topics.get(topicId);
  if (!t) return;
  app.overlay = {
    kind: "menu", x: e.clientX, y: e.clientY, context: { topicId },
    items: [
      { label: "New conversation", action: "conversation-new" },
      { label: "Details", action: "topic-details" },
      ...(app.canCall({ topicId }) ? [{ label: "Call", action: "call" }] : []),
      { label: "Rename", action: "topic-rename" },
      { label: "Move", action: "topic-move" },
      ...reorderItems(app, t),
      { label: "New child topic", action: "topic-new" },
      { label: t.pinned ? "Unpin" : "Pin", action: "pin-toggle" },
      { label: t.locked ? "Unlock" : "Lock", action: "topic-lock" },
      { label: "Colour", action: "topic-color" },
      { label: "Notify", action: "topic-notify" },
      ...(app.can("instructions") ? [{ label: "Instructions", action: "topic-instructions" }] : []),
      { label: "Log", action: "topic-log" },
      { label: "Settings", action: "topic-settings" },
      { label: t.state === "closed" ? "Reopen" : "Close", action: "topic-close" },
    ],
  };
  app.redraw();
}

/** "Move up" and "Move down" among its siblings, where there is room (Space t k, Space t j; or drag the row). */
function reorderItems(app: App, t: Topic): { label: string; action: string }[] {
  if (!t.parent_id) return [];
  const sibs = app.tree.children(t.parent_id);
  const at = sibs.findIndex((s) => s.id === t.id);
  return [
    ...(at > 0 ? [{ label: "Move up", action: "topic-up" }] : []),
    ...(at >= 0 && at < sibs.length - 1 ? [{ label: "Move down", action: "topic-down" }] : []),
  ];
}

/** The id of the topic row being dragged; a drop on a sibling's row reorders it there. */
let dragging: string | null = null;

/** Drag a topic row onto a sibling's: the top half puts it before that sibling, the bottom half after. */
function topicDrag(app: App, t: Topic): RowDrag {
  const clear = (el: HTMLElement) => el.classList.remove("drop-before", "drop-after");
  const lower = (e: DragEvent) => {
    const box = (e.currentTarget as HTMLElement).getBoundingClientRect();
    return e.clientY > box.top + box.height / 2;
  };
  return {
    draggable: !!t.parent_id && app.wide, // a narrow window's long press opens the menu (Move up, Move down) instead
    onDragStart: (e) => {
      dragging = t.id;
      e.dataTransfer?.setData("text/plain", t.title);
      if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
    },
    onDragEnd: () => { dragging = null; },
    onDragOver: (e) => {
      const el = e.currentTarget as HTMLElement;
      if (!dragging || app.tree.dropBefore(dragging, t.id, lower(e)) === undefined) return clear(el);
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      el.classList.toggle("drop-after", lower(e));
      el.classList.toggle("drop-before", !lower(e));
    },
    onDragLeave: (e) => clear(e.currentTarget as HTMLElement),
    onDrop: (e) => {
      clear(e.currentTarget as HTMLElement);
      const moved = dragging;
      dragging = null;
      const before = moved ? app.tree.dropBefore(moved, t.id, lower(e)) : undefined;
      if (!moved || before === undefined) return;
      e.preventDefault();
      app.run(() => app.requests.moveTopic(moved, t.parent_id!, before));
    },
  };
}

export function conversationMenu(app: App, e: MouseEvent, convId: string): void {
  const c = app.store.conversations.get(convId);
  if (!c) return;
  app.overlay = {
    kind: "menu", x: e.clientX, y: e.clientY, context: { convId },
    items: [
      ...(app.canCall({ conversationId: convId }) ? [{ label: "Call", action: "call" }] : []),
      { label: "Rename", action: "conversation-rename" },
      { label: "Move to topic", action: "conversation-move" },
      { label: "Make a topic of this", action: "conversation-promote" },
      { label: c.pinned ? "Unpin" : "Pin", action: "pin-toggle" },
      { label: c.unread > 0 ? "Mark read" : "Mark unread", action: "toggle-read" },
      { label: "Model and effort", action: "conversation-model-effort" },
      ...(app.offers("conversation-voice-model") ? [{ label: "Voice model and effort", action: "conversation-voice-model" }] : []),
      ...(c.closed || c.trashed_at !== null ? [] : [{ label: "Compact context", action: "conversation-compact" }]),
      { label: "Start over", action: "conversation-clear" },
      { label: c.trashed_at !== null ? "Restore" : "Move to trash", action: "conversation-trash" },
    ],
  };
  app.redraw();
}

/** In the installed app: notifications offered on Home, turned on by a tap (iOS asks only from one). */
function PushOffer(props: { app: App }) {
  const { app } = props;
  const [, setShown] = useState(0);
  const [error, setError] = useState("");
  if (!pushOffered(app.store.server?.capabilities)) return null;
  const done = () => setShown((n) => n + 1);
  return (
    <div class="pushoffer" data-push-offer>
      <span class="grow">{error || "Get a notification when an agent writes to you."}</span>
      <button class="pill primary" onClick={() => void enablePush(app.api).then(done, (e) => setError("Not turned on: " + (e instanceof Error ? e.message : String(e))))}>Turn on notifications</button>
      <button class="pill" onClick={() => { dismissPushOffer(); done(); }}>Not now</button>
    </div>
  );
}

/** "working · 42s", from when the server says the turn started (so it is right after a reload or on another device). */
export function Working(props: { app: App; at: number | null; queued: boolean }) {
  useTick(1000);
  if (props.queued) return <span class="meta">queued</span>;
  return <span class="meta">working{props.at !== null && ` · ${elapsed(props.app.store.serverNow() - props.at)}`}</span>;
}

/**
 * A working conversation's second line after the path in Recent: the turn under way, and what runs in the background (2.12), each
 * task by name with how long it has run; the tooltip lists them all.
 */
export function RunningNote(props: { app: App; c: Conversation }) {
  const { app, c } = props;
  useTick(1000);
  const now = app.store.serverNow();
  const tasks = backgroundTasks(c);
  const title = tasks.map((t) => `${taskKind(t.kind)}: ${t.description} (${ranFor(now - t.started_at)})`).join("\n") || undefined;
  if (c.run !== "idle") {
    return (
      <>
        <Working app={app} at={c.run_started_at} queued={c.run === "queued"} />
        {tasks.length > 0 && <span class="meta background" title={title}>+{tasks.length} in background</span>}
      </>
    );
  }
  const line = backgroundLine(c, now);
  return line ? <span class="meta background" title={title}>{line}</span> : null;
}

/**
 * A topic row, the same wherever topics are listed. The arrow is there only when the topic has
 * something below it; it and the title fold and unfold in place (there is no topic screen to open).
 * The plus beside the title starts a new conversation in the topic.
 */
export function TopicRow(props: { app: App; pane: "home" | "topic"; row: Extract<Row, { kind: "topic" }>; n: Numbering }) {
  const { app, pane, row, n } = props;
  const t = row.topic;
  return (
    <RowShell app={app} pane={pane} rowKey={row.key} n={n} class={"tree topic" + (t.state === "closed" ? " closed" : "")} onMenu={(e) => topicMenu(app, e, t.id)} drag={topicDrag(app, t)}>
      <Guides guides={row.guides} />
      {row.foldable ? (
        <button
          class="arrow" style={{ color: tint(row.color) }} aria-label={row.folded ? "Unfold" : "Fold"} aria-expanded={!row.folded} tabIndex={-1}
          onClick={(e) => { e.stopPropagation(); app.pane = pane; app.cursor[pane] = row.key; app.toggleFold(t.id, pane); }}
        >
          <Chevron open={!row.folded} />
        </button>
      ) : <span class="arrow none" />}
      <span class="title"><Glyph {...glyphOf(t)} />{t.title}</span>
      <button class="newconv" aria-label={`New conversation in ${t.title}`} title={`New conversation in ${t.title} (Space c n)`} tabIndex={-1}
        onClick={(e) => { e.stopPropagation(); app.pane = pane; app.cursor[pane] = row.key; app.draftConversation(t.id); }}>
        <Plus size={13} />
      </button>
      {t.pinned && <span class="glyph"><Pin /></span>}
      {t.locked && <span class="glyph"><Lock /></span>}
      <MarkCell info={row.mark} app={app} topic />
    </RowShell>
  );
}

/** A conversation nested under an unfolded topic: a lighter row without an arrow. */
export function TreeConvRow(props: { app: App; pane: "home" | "topic"; row: Extract<Row, { kind: "conv" }>; n: Numbering }) {
  const { app, pane, row, n } = props;
  const c = row.conv;
  return (
    <RowShell app={app} pane={pane} rowKey={row.key} n={n} class="tree conv" onMenu={(e) => conversationMenu(app, e, c.id)}>
      <Guides guides={row.guides} />
      <span class="title">{c.title}</span>
      <DeployChip app={app} c={c} />
      {c.pinned && <span class="glyph"><Pin /></span>}
      <MarkCell info={conversationMark(c)} app={app} at={c.last_activity_at} />
    </RowShell>
  );
}

export function HomeRow(props: { app: App; row: Row; n: Numbering }) {
  const { app, row, n } = props;
  const now = app.store.serverNow();
  switch (row.kind) {
    case "header": return <SectionLabel label={row.label} count={row.count} />;
    case "pin": return null; // drawn together, as pills
    case "conv": {
      const c = row.conv;
      const menu = (e: MouseEvent) => conversationMenu(app, e, c.id);
      if (row.where === "recent") {
        const r = row.reminder;
        const mark = conversationMark(c).mark;
        if (r) {
          return (
            <RowShell app={app} pane="home" rowKey={row.key} n={n} class={`card step-${r.step}`} onMenu={menu}>
              <div class="cardbody">
                <div class="line1">
                  <span class="title">{r.text || c.title}</span>
                  {r.step !== "quiet" && <span class={`chip step-${r.step}`}>{r.step}</span>}
                  <span class="meta">{ago(r.created_at, now)}</span>
                </div>
                <div class="line2">
                  <PathText path={c.topic_path} />
                  <span class="actions">
                    <button class="pill primary" onClick={(e) => { e.stopPropagation(); app.run(() => app.requests.reminderAction(r.id, "done")); }}>Done</button>
                    <button class="pill" onClick={(e) => { e.stopPropagation(); app.run(() => app.requests.reminderAction(r.id, "snooze")); }}>Snooze</button>
                  </span>
                </div>
              </div>
            </RowShell>
          );
        }
        if (isWorking(c)) {
          return (
            <RowShell app={app} pane="home" rowKey={row.key} n={n} class="two" onMenu={menu}>
              <MarkGlyph mark={c.bucket === "needs_you" ? "needs_you" : "running"} />
              <div class="lines">
                <div class="line1"><span class="title">{c.title}</span><DeployChip app={app} c={c} /></div>
                <div class="line2"><PathText path={c.topic_path} /><RunningNote app={app} c={c} /></div>
              </div>
            </RowShell>
          );
        }
        return (
          <RowShell app={app} pane="home" rowKey={row.key} n={n} class="two" onMenu={menu}>
            {mark === "none" ? <span class="mark blank" /> : <MarkGlyph mark={mark} />}
            <div class="lines">
              <div class="line1"><span class="title">{c.title}</span><DeployChip app={app} c={c} /><span class="meta">{ago(c.last_activity_at, now)}</span></div>
              <div class="line2"><PathText path={c.topic_path} />{c.attention_reasons.includes("failed") && <span class="chip danger">failed</span>}</div>
            </div>
          </RowShell>
        );
      }
      return <TreeConvRow app={app} pane="home" row={row} n={n} />;
    }
    case "topic": return <TopicRow app={app} pane="home" row={row} n={n} />;
    case "action":
      if (row.topicId) {
        // A tree's "Show older": in line with the conversations above it.
        return (
          <RowShell app={app} pane="home" rowKey={row.key} n={n} class="tree conv older">
            <Guides guides={row.guides ?? []} />
            <span class="title">{row.label}</span>
          </RowShell>
        );
      }
      return (
        <RowShell app={app} pane="home" rowKey={row.key} n={n} class={"action " + row.action}>
          {row.action === "new-topic" && <Plus size={14} />}
          <span class="title">{row.label}</span>
        </RowShell>
      );
    default: return null;
  }
}

/** The subscription's usage (2.10; multi-provider in 2.20): in the tab strip when there is one (Shell.tsx), else
 * beside Home's title. Providers side by side, each one's windows stacked behind its mark (even when it is the only
 * one, Alan 2026-12-16), as in the Android app. The provider the open conversation's next turn runs on has its mark
 * in color, as on a model pill (Alan, 2026-12-19; web only: the phone hides the meter inside a conversation). */
export function UsageMeter({ app }: { app: App }) {
  const now = app.store.serverNow();
  const providers = providerUsageViews(app.store.usage, now);
  if (providers.length === 0) return null;
  const current = app.wide || app.pane === "conv" ? app.convProvider() : null;
  const skew = app.store.skew;
  const multi = providers.length > 1;
  const title = providers.map((p) => {
    const asOf = ago(p.observedAt, now);
    const lines = p.windows.map((w) => `${multi ? `${p.label} ` : ""}${w.long}: ${w.pct}% used, `
      + (w.resetsIn === null ? "reset since" : `resets ${due(w.resetsAt, now, skew)} (in ${untilText(w.resetsIn)})`));
    return `${lines.join("\n")}\n${multi ? `${p.label}: as` : "As"} of the last turn${asOf === "now" ? ", just now" : `, ${asOf} ago`}`;
  }).join("\n\n");
  return (
    <span class={"usage" + (multi ? " multi" : "")} role="img" aria-label={title} title={title}>
      {providers.map((p) => (
        <span key={p.key} class={"usagegroup" + (p.key === current ? " current" : "")}>
          {hasProviderMark(p.key)
            ? <span class={"usagebadge" + (p.key === current ? " current" : "")} aria-hidden="true">
                {p.key === current ? <ModelMark provider={p.key} size={12} /> : <ProviderMark provider={p.key} />}
              </span>
            : <span class="usagebadge" aria-hidden="true">{p.badge}</span>}
          <span class="usagewins">
            {p.windows.map((w) => (
              <span key={w.short} class={"usagewin " + w.level}>
                <span class="usagelabel">{w.left}</span>
                <span class="usagebar"><i style={{ width: `${Math.min(100, w.pct)}%` }} /></span>
                <span class="usagepct">{w.pct}%</span>
              </span>
            ))}
          </span>
        </span>
      ))}
    </span>
  );
}

export function Home() {
  const app = useApp();
  useTick(30000);
  const rows = app.homeRows();
  const system = app.tree.systemTopic(app.mode());
  const n = numbering(app, "home");
  const pins = rows.filter((r) => r.kind === "pin");
  const rest = rows.filter((r) => r.kind !== "pin" && r.key !== "h:pinned");
  // The footer holds the tree's own actions (New topic, Show closed); a tree's "Show older" and Recent's
  // "Show more"/"Show fewer" stay in line where they are.
  const inFooter = (r: Row) => r.kind === "action" && !r.topicId && r.action !== "more-recent" && r.action !== "fewer-recent";
  const footer = rest.filter(inFooter);
  return (
    <section class={"pane home" + (app.pane === "home" ? " focused" : "")} data-pane="home" aria-label="Home">
      <header class="panehead">
        {/* Without a tab strip the title and the usage meter share a column: side by side, or on a narrow Home
            the title above the meter (styles.css, "titlecol"). With one, the meter is in the strip. */}
        <div class="titlecol">
          {system ? (
            <h1 class="systemtitle" style={{ "--longest": longestWord(system.title) }}><button class="link" title={`Open ${system.title}`} onClick={() => app.showTopic(system.id, { focus: true })}><MachineIcon topic={system} size={18} />{system.title}</button></h1>
          ) : <h1>Claub</h1>}
          {!app.tree.hasSystem() && <UsageMeter app={app} />}
        </div>
        <span class="grow" />
        {/* The label hides when Home is too narrow for it (styles.css, "home" container); aria-label keeps the name. */}
        {system ? <button class="pill askbtn" aria-label="New" title={`New conversation in ${system.title} (Space a)`} onClick={() => app.act("ask")}><Compose size={14} /> <span class="asklabel">New</span></button>
          : app.can("route") && <button class="pill askbtn" aria-label="Ask" title="Ask (Space a): Claub sends it where it belongs" onClick={() => app.act("ask")}><Compose size={14} /> <span class="asklabel">Ask</span></button>}
        <IconButton label="Search (Space f)" onClick={() => app.pick("topics")}><Search size={16} /></IconButton>
        <IconButton label="Settings" onClick={() => app.act("settings")}><Sliders size={16} /></IconButton>
      </header>
      <PushOffer app={app} />
      <div class="scroller" data-scroller role="listbox" aria-label="Home">
        {!app.store.ready && <div class="empty">{app.store.conn === "offline" ? "Offline, and nothing is stored on this device yet." : "Loading…"}</div>}
        {pins.length > 0 && (
          <>
            <SectionLabel label="Pinned" count={null} />
            <div class="pins">
              {pins.map((r) => r.kind === "pin" && (
                <RowShell app={app} pane="home" rowKey={r.key} n={n} class="pinpill" tag="span" noNumber>
                  {r.index < 4 && <span class="pinnum">{r.index + 1}</span>}
                  <Trail trail={r.trail} />
                  <MarkGlyph mark={r.mark.mark} />
                  <span class="title">{r.title}</span>
                </RowShell>
              ))}
            </div>
          </>
        )}
        {rest.filter((r) => !inFooter(r)).map((row) => <HomeRow key={row.key} app={app} row={row} n={n} />)}
        <div class="footrow">{footer.map((row) => <HomeRow key={row.key} app={app} row={row} n={n} />)}</div>
      </div>
      <FilterLine app={app} pane="home" />
    </section>
  );
}
