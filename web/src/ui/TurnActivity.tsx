// Running and completed turn activity: timeline steps, folded activity capsules and live streaming replies.
import type { ComponentChildren } from "preact";
import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import type { ActivityItem, Message } from "@protocol";
import { activityLine, elapsed } from "../model/fmt.ts";
import { heldMessages, inlineSteers, liveTurnShown, stepsSpanSeconds, toolCategory, turnSteers, withSteers } from "../model/steps.ts";
import type { App } from "./app.ts";
import { Attachments } from "./Attachments.tsx";
import { useLiveReply, useTick } from "./hooks.ts";
import { Chevron, EditIcon, FileDoc, Fold, Globe, Layers, Plug, Search, Server, Spark, Terminal } from "./icons.tsx";
import { LiveThrottle, renderMarkdown } from "./markdown.ts";
import { Markdown, MarkdownHtml } from "./parts.tsx";

/**
 * A reply as it is written. Rendering parses and sanitises the whole text, so it is done at most every
 * `LIVE_RENDER_MS` however fast the deltas come (a timer draws the newest text after the last one), and
 * not cached, since no prefix is shown again.
 */
function LiveMarkdown(props: { app: App; text: string }) {
  const throttle = useRef<LiveThrottle | null>(null);
  throttle.current ??= new LiveThrottle();
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [, set] = useState(0);
  const { text, wait } = throttle.current.take(props.text, performance.now());
  useEffect(() => {
    if (wait > 0 && timer.current === null) {
      timer.current = setTimeout(() => {
        timer.current = null;
        set((n) => n + 1);
      }, wait);
    }
  });
  useEffect(() => () => { if (timer.current !== null) clearTimeout(timer.current); }, []);
  const html = useMemo(() => renderMarkdown(text, { live: true }), [text]);
  return <MarkdownHtml app={props.app} html={html} />;
}

/** How many of a running turn's latest steps show before the rest fold into "N earlier steps". */
const LIVE_STEPS = 12;

/** Monochrome icon for a tool call's category. */
function ToolIcon(props: { item: ActivityItem }) {
  switch (toolCategory(props.item)) {
    case "mcp": return <Plug size={12} />;
    case "file": return <FileDoc size={12} />;
    case "search": return <Search size={12} />;
    case "edit": return <EditIcon size={12} />;
    case "web": return <Globe size={12} />;
    case "terminal": return <Terminal size={12} />;
  }
}

/**
 * A turn's steps in order along a vertical timeline rail: each narration as readable text (the
 * latest one in full text colour, earlier ones gray), and consecutive tool calls connected on a
 * hairline rail with monochrome category icons, amber nodes for writes, and a live spinning ring
 * + shimmer on the step currently under way: the first of `running` (2.48), not the last step, which
 * may only be waiting for it. The others of `running` are dimmed until their turn comes. A click on a tool row expands its full detail.
 * `steers` are messages sent into the turn while it ran: each is drawn where the agent read it, with its files.
 */
export function TurnSteps(props: { app: App; items: ActivityItem[]; running?: string[]; steers?: Message[] }) {
  const { items, running = [] } = props;
  let latest = -1;
  items.forEach((item, i) => { if (item.kind === "narration") latest = i; });
  const entries = withSteers(items, props.steers ?? []);
  const isTool = (idx: number) => {
    const e = entries[idx];
    return e?.kind === "item" && e.item.kind === "tool";
  };
  return (
    <div class="steps">
      {entries.map((entry, e) => {
        if (entry.kind === "steer") {
          const m = entry.message;
          return <SteerBubble key={"s:" + m.id} app={props.app} message={m} />;
        }
        const { item, index: i } = entry;
        if (item.compaction) return (
          <div class="compaction" key={item.id}>
            <span class="rule" /><span class="label"><Fold size={13} />{item.text}</span><span class="rule" />
          </div>
        );
        return item.kind === "narration"
          ? <div class={"step-narration" + (i === latest ? " latest" : "")} key={item.id}><Markdown app={props.app} text={(item.text ?? "").trim()} /></div>
          : <ToolStep key={item.id} item={item} now={item.id === running[0]} waiting={running.indexOf(item.id) > 0} railTop={isTool(e - 1)} railBot={isTool(e + 1)} />;
      })}
    </div>
  );
}

/** A message sent into the running turn: where the agent read it, or (`held`) dimmed at the end until it does. */
function SteerBubble(props: { app: App; message: Message; held?: boolean }) {
  const { app, message: m, held } = props;
  return (
    <div class={"step-steer" + (held ? " pending held" : "")} data-steer data-held={held || undefined}>
      {(m.text || !m.attachments.length) && <div class="bubble">{m.text}</div>}
      {m.attachments.length > 0 && <Attachments app={app} attachments={m.attachments} />}
      <div class="sendstate">{held ? <><span class="spinner" aria-hidden="true" />{m.steered ? "not read yet" : m.turn_id ? "queued" : "sending…"}</> : m.accepted_at != null ? "accepted by backend" : "joined the running turn"}</div>
    </div>
  );
}

function ToolStep(props: { item: ActivityItem; now: boolean; waiting: boolean; railTop: boolean; railBot: boolean }) {
  const [whole, setWhole] = useState(false);
  const { item, now, waiting, railTop, railBot } = props;
  const line = activityLine(item);
  const preview = item.description?.trim() || line.detail;
  const detail = whole && line.detail ? line.detail : preview;
  const cls = "liveitem"
    + (item.subagent ? " sub" : "")
    + (railTop ? " rail-top" : "")
    + (railBot ? " rail-bot" : "")
    + (whole ? " whole" : "")
    + (waiting ? " waiting" : "")
    + (now ? " now" : item.changing ? " changing" : "");
  return (
    <div class={cls} title={whole ? "Shorten" : "Show all of it"} onClick={(e) => { e.stopPropagation(); setWhole(!whole); }}>
      <span class="step-node" aria-hidden="true" />
      <span class="step-body">
        <span class="step-ico" aria-hidden="true"><ToolIcon item={item} /></span>
        <b class={now ? "shimmer" : undefined}>{line.label}</b>
        {item.remote && <span class="step-remote" title={`On ${item.remote}`}><Server />{item.remote}</span>}
        {item.subagent && <span class="step-sub">sub</span>}
        {detail && <span class="step-detail">{detail}</span>}
      </span>
    </div>
  );
}

/** A finished turn's tool activity: a compact surface capsule unfolding to its timeline steps. */
export function ActivityFold(props: { app: App; message: Message }) {
  const [open, setOpen] = useState(false);
  const a = props.message.activity;
  const summary = a?.summary || props.message.text;
  const dur = a ? stepsSpanSeconds(a.items) : null;
  return (
    <div class="activity">
      <button class="fold" onClick={(e) => { e.stopPropagation(); setOpen(!open); }} aria-expanded={open}>
        <Layers size={12} />
        <span class="fold-summary">{summary}</span>
        {dur !== null && <span class="fold-dur">{elapsed(dur)}</span>}
        <Chevron open={open} size={12} />
      </button>
      {open && a && <TurnSteps app={props.app} items={a.items} steers={turnSteers(props.app.store.messages.get(props.message.conversation_id) ?? [], props.message.turn_id)} />}
    </div>
  );
}

/**
 * While a turn runs: its timeline steps, the provisional reply as it streams, and the Shimmer
 * Frontier at the thread's foot (breathing four-point spark + shimmer label when queued or thinking
 * before/between tools; while a tool runs, its own rail node spins and shimmers). Under it all are held the
 * messages the agent has not read yet, then what is still being sent (`children`): each moves up among the steps
 * when it is read (Alan, 2026-12-28).
 */
export function LiveTurn(props: { app: App; convId: string; children?: ComponentChildren }) {
  const { app } = props;
  useTick(1000);
  useLiveReply(app, props.convId);
  const conv = app.conversation(props.convId);
  const turn = app.store.liveTurn(props.convId);
  const [all, setAll] = useState(false);
  if (!liveTurnShown(conv, turn)) return null;
  const steps = turn?.items ?? [];
  const messages = app.store.messages.get(props.convId) ?? [];
  const steers = inlineSteers(messages, conv, turn);
  const held = heldMessages(messages, conv);
  const writing = !!turn?.text;
  const state = conv.run === "queued" ? "queued" : writing ? "writing" : "working";
  const since = conv.run_started_at ?? null;
  const statusLabel = state === "working" && since !== null ? `working · ${elapsed(app.store.serverNow() - since)}` : state;
  const running = state === "working" ? turn?.running ?? [] : [];
  // The step under way never folds away, however many calls were made after it.
  const current = steps.findIndex((item) => item.id === running[0]);
  const toolActive = current >= 0;
  const latest = Math.max(0, steps.length - LIVE_STEPS);
  const hidden = all ? 0 : toolActive ? Math.min(latest, current) : latest;
  // A local model's server says what the turn waits on (2.42): it replaces the default wait label, and shows while text streams too.
  const waitingOn = state !== "queued" ? turn?.status ?? null : null;
  const fallback = steps.length ? "Waiting for the next step…" : "Waiting for a response…";
  const compacting = conv.compaction === "running";
  const compactQueued = conv.compaction === "queued";
  const showFrontier = compacting || state === "queued" || (state === "working" && !toolActive) || !!waitingOn;
  return (
    <div class="liveturn" data-live data-run={state} role="status" aria-label={statusLabel}>
      {(steps.length > 0 || steers.length > 0) && (
        <div class="livesteps">
          {hidden > 0 && <button class="earlier" onClick={(e) => { e.stopPropagation(); setAll(true); }}>{hidden} earlier step{hidden === 1 ? "" : "s"}</button>}
          <TurnSteps app={app} items={steps.slice(hidden)} steers={steers} running={running} />
        </div>
      )}
      {writing && <div class="agent provisional" aria-live="polite"><LiveMarkdown app={app} text={turn!.text} /><span class="caretblink" /></div>}
      {showFrontier && (
        <div class={"frontier" + (state === "queued" ? " queued" : "")} data-frontier>
          <Spark size={14} queued={state === "queued"} />
          <span class="waiting-on">
            <span class={"shimmer" + (state === "queued" ? " queued" : "")}>
              {compacting ? "Compacting context…" : state === "queued" ? (compactQueued ? "Compaction queued" : "Queued…") : waitingOn?.text ?? fallback}
            </span>
            {waitingOn?.phase === "prompt" && waitingOn.progress !== null && (
              <span class="waitbar" role="progressbar" aria-valuemin={0} aria-valuemax={100}
                aria-valuenow={Math.round(waitingOn.progress * 100)}>
                <span style={{ width: `${Math.round(waitingOn.progress * 100)}%` }} />
              </span>
            )}
          </span>
        </div>
      )}
      {compactQueued && state !== "queued" && <div class="frontier queued">Compaction queued</div>}
      {held.map((m) => <SteerBubble key={"h:" + m.id} app={app} message={m} held />)}
      {props.children}
    </div>
  );
}
