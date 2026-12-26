// Pieces every list shares: the five marks, coloured paths, swatches, guide lines and the row shell
// that draws the cursor, the relative number and a jump label.
import type { ComponentChildren, JSX } from "preact";
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { PathSegment, Topic, TopicColor } from "@protocol";
import type { MarkInfo } from "../model/tree.ts";
import { ago, due } from "../model/fmt.ts";
import type { App, Pane } from "./app.ts";
import { claubLink } from "../model/links.ts";
import { wakeDue } from "../model/continuation.ts";
import type { Conversation } from "@protocol";
import { Clock, Restart, Terminal } from "./icons.tsx";
import { renderMarkdown } from "./markdown.ts";

/** The palette a topic's colour is chosen from (`unknown` is never sent, so it is not offered). */
export const PALETTE: TopicColor[] = ["red", "orange", "amber", "green", "teal", "cyan", "blue", "indigo", "pink", "slate"];

export const NOTIFY_WORDS: Record<string, string> = { all: "Everything", needs_you: "Only what needs you", none: "Nothing" };

/** A topic colour as CSS. None and `unknown` (a name this build does not know) draw neutral. */
export function tint(color: TopicColor | null | undefined): string {
  return color && color !== "unknown" ? `var(--tc-${color})` : "var(--text-3)";
}

/** needs you ●, unread ○, running ◐ (the only thing in a list that moves), waiting ◷. */
export function MarkGlyph(props: { mark: MarkInfo["mark"] }) {
  switch (props.mark) {
    case "needs_you": return <span class="mark needs" role="img" aria-label="needs you" />;
    case "unread": return <span class="mark unread" role="img" aria-label="unread" />;
    case "running": return <span class="mark running" role="img" aria-label="running" />;
    case "waiting": return <span class="mark waiting" role="img" aria-label="waiting"><Clock size={13} /></span>;
    default: return null;
  }
}

/** A row's right edge: the mark, then a count (a topic) or a time (a conversation). */
export function MarkCell(props: { info: MarkInfo; app: App; at?: number; topic?: boolean }) {
  const { info, app } = props;
  const now = app.store.serverNow();
  let text = "";
  if (info.mark === "waiting" && info.at !== null) text = due(info.at, now, app.store.skew);
  else if (props.topic) text = info.count ? String(info.count) : "";
  else if (info.mark === "running") text = info.queued ? "queued" : "now";
  else if (props.at !== undefined) text = ago(props.at, now);
  return (
    <span class={`markcell ${info.mark}`}>
      <MarkGlyph mark={info.mark} />
      {text && <span class="meta">{text}</span>}
    </span>
  );
}

/** A path as coloured segments: each title in its own topic's colour. */
export function PathText(props: { path: PathSegment[]; onOpen?: (id: string) => void }) {
  return (
    <span class="path">
      {props.path.map((seg, i) => (
        <>
          {i > 0 && <span class="sep"> › </span>}
          {props.onOpen
            ? <button class="seg" style={{ color: tint(seg.color) }} onClick={(e) => { e.stopPropagation(); props.onOpen!(seg.id); }}><Glyph emoji={seg.emoji} icon={seg.icon_path} />{seg.title}</button>
            : <span class="seg" style={{ color: tint(seg.color) }}><Glyph emoji={seg.emoji} icon={seg.icon_path} />{seg.title}</span>}
        </>
      ))}
    </span>
  );
}

/** A topic's own emoji (2.14) or Material Design icon (2.44, its SVG path), before its title; nothing when it has
 * neither. Neither is ever inherited. */
export function Glyph(props: { emoji?: string | null; icon?: string | null }) {
  if (props.icon) return <IconSvg path={props.icon} class="emoji mdi" />;
  return props.emoji ? <span class="emoji" aria-hidden="true">{props.emoji}</span> : null;
}

/** A Material Design icon's path (viewBox 0 0 24 24) as a 1em glyph in the text's colour. */
export function IconSvg(props: { path: string; class?: string; size?: number | string }) {
  const size = props.size ?? "1em";
  return <svg class={props.class} viewBox="0 0 24 24" width={size} height={size} fill="currentColor" aria-hidden="true"><path d={props.path} /></svg>;
}

/** A topic's own emoji and icon path, as `Glyph` takes them. */
export function glyphOf(topic: { settings: Record<string, unknown>; icon_path?: string | null }): { emoji: string | null; icon: string | null } {
  const e = topic.settings.emoji;
  return { emoji: typeof e === "string" && e ? e : null, icon: topic.icon_path ?? null };
}

export function Swatch(props: { color: TopicColor | null }) {
  if (!props.color) return null;
  return props.color === "unknown"
    ? <span class="swatch unknown" title="a colour this version does not know" />
    : <span class="swatch" style={{ background: tint(props.color) }} />;
}

/** A path where there is no room for words: one small square per topic, top down. */
export function Trail(props: { trail: (TopicColor | null)[] }) {
  if (props.trail.every((c) => c === null)) return null;
  return <span class="trail">{props.trail.slice(-4).map((c) => <i style={{ background: tint(c) }} />)}</span>;
}

/** One guide line per unfolded ancestor, outermost first, each in that ancestor's colour. */
export function Guides(props: { guides: (TopicColor | null)[] }) {
  return <>{props.guides.map((c) => <span class="guide"><i style={{ background: tint(c) }} /></span>)}</>;
}

export interface Numbering {
  keys: string[];
  cursor: string | null;
  at: number;
}

export function numbering(app: App, pane: Pane): Numbering {
  const keys = app.keysOf(pane);
  const cursor = app.cursorOf(pane);
  return { keys, cursor, at: cursor ? keys.indexOf(cursor) : -1 };
}

/** What makes a row draggable and a drop target. */
export type RowDrag = {
  draggable: boolean;
  onDragStart: (e: DragEvent) => void; onDragEnd: (e: DragEvent) => void; onDragOver: (e: DragEvent) => void;
  onDragLeave: (e: DragEvent) => void; onDrop: (e: DragEvent) => void;
};

const LONG_PRESS_MS = 500;

/** The shell of a row the cursor can be on. A click puts the cursor there and opens it. */
export function RowShell(props: {
  app: App; pane: Pane; rowKey: string; n: Numbering; class?: string; children: ComponentChildren;
  onClick?: (e: MouseEvent) => void; onMenu?: (e: MouseEvent) => void; tag?: "div" | "span"; noNumber?: boolean;
  /** Drag-and-drop handlers and `draggable` (topic rows reorder this way). */
  drag?: RowDrag;
}) {
  const { app, pane, rowKey, n } = props;
  const cursor = n.cursor === rowKey;
  const focused = app.pane === pane;
  const index = n.keys.indexOf(rowKey);
  const filtering = app.filter?.pane === pane && app.filter.text !== "";
  // Every list row of the open conversation is marked, wherever the cursor is (Alan, 2026-12-05).
  const open = pane !== "conv" && app.convId !== null && /^(tc|run|rec|c|pin):/.test(rowKey) && rowKey.slice(rowKey.indexOf(":") + 1) === app.convId;
  const cls = ["row", props.class ?? "", cursor ? "cursor" : "", cursor && focused ? "active" : "", open ? "open" : "",
    filtering ? (app.matches(pane, rowKey) ? "match" : "nomatch") : ""].join(" ");
  const click = (e: MouseEvent) => {
    app.pane = pane;
    if (pane !== "conv") app.cursor[pane] = rowKey; // a message is never selected
    if (props.onClick) props.onClick(e);
    else app.open(pane, rowKey);
    app.redraw();
  };
  const menu = (e: MouseEvent) => {
    if (!props.onMenu) return;
    e.preventDefault();
    app.pane = pane;
    if (pane !== "conv") app.cursor[pane] = rowKey;
    props.onMenu(e);
  };
  // A long press (touch) opens the row's menu, as a right click does: iOS has no contextmenu for it. Its
  // touchend is cancelled, so no click (the row opening) and no mouse events (the menu's scrim closing) follow.
  const press = (e: TouchEvent) => {
    if (!props.onMenu || e.touches.length !== 1) return;
    const t = e.touches[0];
    const start = { x: t.clientX, y: t.clientY };
    const el = e.currentTarget as HTMLElement;
    let fired = false;
    const timer = setTimeout(() => {
      fired = true;
      menu({ clientX: start.x, clientY: start.y, preventDefault() {} } as MouseEvent);
    }, LONG_PRESS_MS);
    const move = (m: TouchEvent) => {
      const p = m.touches[0];
      if (p && Math.hypot(p.clientX - start.x, p.clientY - start.y) > 10) done();
    };
    const end = (u: TouchEvent) => {
      if (fired && u.cancelable) u.preventDefault();
      done();
    };
    const done = () => {
      clearTimeout(timer);
      el.removeEventListener("touchmove", move);
      el.removeEventListener("touchend", end);
      el.removeEventListener("touchcancel", done);
    };
    el.addEventListener("touchmove", move, { passive: true });
    el.addEventListener("touchend", end);
    el.addEventListener("touchcancel", done);
  };
  const Tag = (props.tag ?? "div") as "div";
  // relative numbers in the lists only, not beside messages (a count such as 5j still works there)
  const number = !props.noNumber && pane !== "conv" && app.saved.numbers && app.wide && focused && index >= 0 && n.at >= 0;
  return (
    <Tag class={cls} data-key={rowKey} role="option" aria-selected={cursor} onClick={click} onContextMenu={menu} onTouchStart={props.onMenu ? press : undefined} {...props.drag}>
      {!props.noNumber && <span class="num">{number ? (index === n.at ? "" : Math.abs(index - n.at)) : ""}</span>}
      {props.children}
    </Tag>
  );
}

export function SectionLabel(props: { label: string; count: number | null }) {
  return <div class="section">{props.label}{props.count !== null && <span class="count">{props.count}</span>}</div>;
}

/**
 * A round icon button. With `onHold`, holding it (a long press with a finger or the mouse) or a right click does that
 * instead of its click: the click that ends the hold is swallowed.
 */
export function IconButton(props: { label: string; onClick: (e: MouseEvent) => void; onHold?: (e: MouseEvent) => void; class?: string; children: JSX.Element }) {
  // Kept across redraws: the hold's own overlay redraws before the click that ends it arrives.
  const press = useRef<{ timer?: ReturnType<typeof setTimeout>; held: boolean; down: boolean }>({ held: false, down: false });
  const { onHold } = props;
  const cls = props.class ? `iconbtn ${props.class}` : "iconbtn";
  if (!onHold) return <button class={cls} title={props.label} aria-label={props.label} onClick={props.onClick}>{props.children}</button>;
  const p = press.current;
  const stop = () => { clearTimeout(p.timer); p.timer = undefined; };
  const up = () => { p.down = false; stop(); };
  const hold = (e: MouseEvent) => { stop(); p.held = true; onHold(e); };
  return (
    <button
      class={cls} title={props.label} aria-label={props.label}
      onPointerDown={(e) => {
        p.held = false;
        p.down = true;
        if (e.button !== 0) return;
        const at = { clientX: e.clientX, clientY: e.clientY, preventDefault() {} } as MouseEvent;
        p.timer = setTimeout(() => hold(at), LONG_PRESS_MS);
      }}
      onPointerUp={up} onPointerLeave={stop} onPointerCancel={up}
      // A touch's long press also fires contextmenu (Android): one hold per press is enough.
      onContextMenu={(e) => { e.preventDefault(); if (!(p.held && p.down)) hold(e); }}
      onClick={(e) => { if (p.held) { p.held = false; e.preventDefault(); return; } props.onClick(e); }}
    >{props.children}</button>
  );
}

/** The filter line at the foot of a pane, as `/` opens it. */
export function FilterLine(props: { app: App; pane: Pane }) {
  const f = props.app.filter;
  if (!f || f.pane !== props.pane) return null;
  const app = props.app;
  if (!f.editing) return <div class="filterline"><span class="slash">/</span>{f.text}<span class="hint">n next · N previous · Esc clears</span></div>;
  return (
    <div class="filterline">
      <span class="slash">/</span>
      <input
        ref={(el) => el?.focus()} value={f.text} aria-label="Filter rows" spellcheck={false}
        onInput={(e) => app.setFilterText((e.target as HTMLInputElement).value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            app.filter = f.text ? { ...app.filter!, editing: false } : null;
            app.redraw();
          } else if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            app.filter = null;
            app.redraw();
          }
        }}
        onBlur={() => {
          if (app.filter?.editing) {
            app.filter = app.filter.text ? { ...app.filter, editing: false } : null;
            app.redraw();
          }
        }}
      />
    </div>
  );
}

/** "wakes at 21:54" or "waiting for restart" (2.29): the conversation's agent carries on here by itself then; nothing otherwise. */
export function WakeChip(props: { app: App; c: Conversation | undefined | null }) {
  const wake = wakeDue(props.c, props.app.store.serverNow(), props.app.store.skew);
  if (!wake) return null;
  return <span class="chip wakedue" title={wake.title}>{wake.restart ? <Restart size={10} /> : <Clock size={10} />}{wake.label}</span>;
}

/** Sanitized HTML of agent text. Its bare links to Claub (`model/links.ts`) read as the title of what they open, and
 *  a link to a conversation or topic opens it here, not in a new tab. */
export function MarkdownHtml(props: { app: App; html: string }) {
  const { app, html } = props;
  const box = useRef<HTMLDivElement>(null);
  const [, redraw] = useState(0);
  const live = useRef(true);
  useEffect(() => { live.current = true; return () => { live.current = false; }; }, []);
  // Before the paint, so a title already known never shows as a URL first.
  useLayoutEffect(() => {
    for (const a of box.current?.querySelectorAll<HTMLAnchorElement>("a[data-bare]") ?? []) {
      const link = claubLink(a.href, location.origin);
      if (!link) continue;
      const text = app.linkTitles.title(link, () => { if (live.current) redraw((n) => n + 1); }) ?? a.getAttribute("href")!;
      if (a.textContent !== text) a.textContent = text;
      a.title = a.href;
    }
  });
  const onClick = (e: MouseEvent) => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = (e.target as Element).closest<HTMLAnchorElement>("a[data-claub]");
    const link = a && claubLink(a.href, location.origin);
    if (!link || link.kind === "page" || (link.kind === "topic" && !app.tree.topic(link.id))) return;
    e.preventDefault();
    e.stopPropagation();
    if (app.overlay) app.closeOverlay();
    if (link.kind === "conversation") app.openConversation(link.id);
    else app.goToTopic(link.id);
  };
  return <div class="md" ref={box} onClick={onClick} dangerouslySetInnerHTML={{ __html: html }} />;
}

/** Agent text rendered from sanitized Markdown. */
export function Markdown(props: { app: App; text: string }) {
  return <MarkdownHtml app={props.app} html={renderMarkdown(props.text)} />;
}

/** A machine's accent (`--system`, which its tab, title and rows use): its top-level topic's colour (Alan, 2026-12-21). */
export function machineAccent(color: TopicColor | null): Record<string, string> | undefined {
  if (!color || color === "unknown") return undefined;
  return { "--system": tint(color), "--system-tint": `color-mix(in srgb, ${tint(color)} 12%, transparent)` };
}

/** A machine's mark: its top-level topic's icon or emoji, else the terminal. */
export function MachineIcon(props: { topic: Topic; size: number }) {
  const { emoji, icon } = glyphOf(props.topic);
  if (icon) return <IconSvg path={icon} size={props.size} />;
  if (emoji) return <span class="machineemoji" aria-hidden="true" style={{ fontSize: `${props.size}px`, lineHeight: 1 }}>{emoji}</span>;
  return <Terminal size={props.size} />;
}
