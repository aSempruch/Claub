// Scrolling conversation thread: message rows, attachments, summarised reports, scroll-follow and jump-to-prompt button.
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { Conversation, Message } from "@protocol";
import { stamp } from "../model/fmt.ts";
import { liveTurnShown } from "../model/steps.ts";
import type { App, ConvRow } from "./app.ts";
import { Attachments } from "./Attachments.tsx";
import { DictatingRow } from "./Dictation.tsx";
import { Chevron, ChevronUp, Fold, Restart } from "./icons.tsx";
import { Markdown, RowShell, numbering, type Numbering } from "./parts.tsx";
import { SecretLine } from "./Secret.tsx";
import { SubagentCard } from "./Subagent.tsx";
import { ActivityFold, LiveTurn } from "./TurnActivity.tsx";

/** An agent's reply with a summary: the summary, and the full report folded under it. */
function SummarisedReply(props: { app: App; message: Message }) {
  const { app, message } = props;
  const open = app.reportOpen(message.id);
  return (
    <div class={"summarised" + (open ? " open" : "")} data-summarised>
      <div class="summary" onClick={(e) => { e.stopPropagation(); app.setReportOpen(message.id); }}>
        <Markdown app={app} text={message.summary!} />
      </div>
      <button class="fold report-fold" onClick={(e) => { e.stopPropagation(); app.setReportOpen(message.id); }}
        aria-expanded={open} title={open ? "Hide the full report (za)" : "Show the full report (za)"}>
        {open ? "Hide the full report" : "Full report"} <Chevron open={open} size={14} />
      </button>
      {open && <div class="report"><Markdown app={app} text={message.text} /></div>}
    </div>
  );
}

function MessageRow(props: { app: App; row: ConvRow; n: Numbering }) {
  const { app, row, n } = props;
  const now = app.store.serverNow();
  if (row.kind === "earlier") {
    return <RowShell app={app} pane="conv" rowKey={row.key} n={n} class="earlier"><span class="title">Earlier messages…</span></RowShell>;
  }
  if (row.kind === "dictating") return <DictatingRow text={row.text} typed={row.typed} />;
  if (row.kind === "outgoing") {
    const o = row.out;
    return (
      <RowShell app={app} pane="conv" rowKey={row.key} n={n} class={"msg user pending" + (o.state === "failed" ? " failed" : "")} onClick={() => undefined}>
        <div class="bubblewrap">
          {o.text && <div class="bubble">{o.text}</div>}
          {!!o.attachments?.length && <Attachments app={app} attachments={o.attachments} />}
          {o.state === "failed" ? (
            <div class="sendstate danger">
              Not sent: {o.error}
              <button class="link" onClick={() => app.outbox.retrySend(o.client_id)}>Retry</button>
              <button class="link" onClick={() => app.outbox.discardSend(o.client_id)}>Discard</button>
            </div>
          ) : <div class="sendstate">{app.store.conn === "online" ? "sending…" : "waiting for a connection"}</div>}
        </div>
      </RowShell>
    );
  }
  const m = row.message;
  const when = <span class="when meta">{stamp(m.at, now, app.store.skew)}</span>;
  let body;
  if (m.role === "user") {
    body = <div class="bubblewrap">{(m.text || !m.attachments.length) && <div class="bubble">{m.text}</div>}{m.steered && <div class="sendstate">{m.accepted_at != null ? "accepted by backend" : "joined the running turn"}</div>}</div>;
  } else if (m.kind === "activity") {
    body = <ActivityFold app={app} message={m} />;
  } else if (m.kind === "failure") {
    body = <div class="notice danger">{m.text}</div>;
  } else if (m.kind === "compaction") {
    body = (
      <div class="compaction" title="Claub compacted the context here: from this line on, the agent sees a summary of what came before.">
        <span class="rule" /><span class="label"><Fold size={13} />{m.text}</span><span class="rule" />
      </div>
    );
  } else if (m.kind === "wake") {
    body = (
      <div class="wake" title="Claub started this turn itself: the time or the restart the agent waited for came, or a restart ended its background tasks.">
        <span class="rule" /><span class="label"><Restart size={13} />{m.text}</span><span class="rule" />
      </div>
    );
  } else if (m.kind === "secret") {
    body = <SecretLine app={app} message={m} />;
  } else if (m.kind === "subagent") {
    body = <SubagentCard app={app} message={m} />;
  } else if (m.role === "notice") {
    body = <div class="notice">{m.text}</div>;
  } else {
    const text = m.summary ? <SummarisedReply app={app} message={m} /> : <Markdown app={app} text={m.text} />;
    body = <div class="agent">{text}{row.activity && <ActivityFold app={app} message={row.activity} />}</div>;
  }
  return (
    <RowShell app={app} pane="conv" rowKey={row.key} n={n} class={`msg ${m.role} kind-${m.kind}${row.run ? " run" : ""}`} onClick={() => undefined}>
      {body}
      {m.attachments.length > 0 && <Attachments app={app} attachments={m.attachments} />}
      {when}
    </RowShell>
  );
}

/**
 * The user message that the reply at the top of [scroller] answers, when it is above the top edge or cut off by it;
 * null when there is none or it already starts in view.
 */
export function askedAbove(scroller: HTMLElement): HTMLElement | null {
  const top = scroller.getBoundingClientRect().top;
  const rows = Array.from(scroller.querySelectorAll<HTMLElement>(".thread > .row"));
  // The row at the top: the last one starting above the top edge, or just under it (the jump leaves a small gap).
  let at = -1;
  for (let i = 0; i < rows.length && rows[i].getBoundingClientRect().top <= top + 16; i++) at = i;
  for (let i = at; i >= 0; i--) {
    if (rows[i].classList.contains("user")) return rows[i].getBoundingClientRect().top < top - 1 ? rows[i] : null;
  }
  return null;
}

/** Within 40 px of the end counts as at it. */
const atEnd = (el: HTMLElement) => el.scrollHeight - el.scrollTop - el.clientHeight < 40;

export function MessageList(props: { app: App; id: string; conv: Conversation | undefined; hasPending: boolean }) {
  const { app, id, conv, hasPending } = props;
  const scroller = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const lastId = useRef<string | null>(null);
  const thread = useRef<HTMLDivElement>(null);
  // A long reply's start, with the user's message above it, is a tap away (mostly for a phone's small screen).
  const [toStart, setToStart] = useState(false);
  const checkStart = () => { const el = scroller.current; setToStart(!!el && askedAbove(el) !== null); };
  // Like a chat app: at the end, the view stays glued to it as messages, steps and the reply grow; scrolled up
  // (more than 40 px from the end), it stays put until the user scrolls back down or sends a message.
  const follow = () => !app.seek && !app.convHeld;
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    if (lastId.current !== id || app.wantBottom) {
      if (app.wantBottom) app.opening = null; // a message was sent: its answer is what comes next
      lastId.current = id;
      app.wantBottom = false;
      stick.current = true;
    }
    // Opened on a reply that waited unread: from its start. One that fits in the view is at the end all the same.
    const start = app.startReply();
    const row = start && app.rowEl("conv", start);
    if (row) {
      app.stopGlide();
      el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top - 8;
      stick.current = atEnd(el);
      app.convHeld = !stick.current;
    }
    if (stick.current && follow()) el.scrollTop = el.scrollHeight;
    checkStart();
  });
  useEffect(() => {
    const shown = () => app.pageShown(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", shown);
    return () => document.removeEventListener("visibilitychange", shown);
  }, [app]);
  // Growth that comes without a redraw (an image loading, a step unfolding) keeps the end in view too.
  useEffect(() => {
    const el = scroller.current, inner = thread.current;
    if (!el || !inner || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => { if (stick.current && follow()) el.scrollTop = el.scrollHeight; checkStart(); });
    ro.observe(inner);
    ro.observe(el);
    return () => ro.disconnect();
  }, [id]);

  const rows = app.convRows();
  // What is still on its way into a running turn (being sent, or a dictation still transcribing) is held at its end,
  // with the messages the agent has not read yet.
  const live = liveTurnShown(conv, conv && app.store.liveTurn(conv.id));
  const unsent: ConvRow[] = live ? rows.filter((r) => r.kind === "dictating" || r.kind === "outgoing") : [];
  const shownRows = unsent.length ? rows.filter((r) => !unsent.includes(r)) : rows;
  const n = numbering(app, "conv");

  return (
    <div class="scroller messages" data-scroller ref={scroller} role="listbox" aria-label="Messages"
      onScroll={(e) => {
        const el = e.currentTarget;
        stick.current = atEnd(el);
        if (stick.current) app.convHeld = false; // back at the end: follow it again
        checkStart();
      }}
      onWheel={() => { app.stopGlide(); app.opening = null; }} onTouchStart={() => { app.stopGlide(); app.opening = null; }}>
      <div class="thread" ref={thread}>
        {rows.length === 0 && !(conv && conv.run !== "idle") && !hasPending && <div class="empty">{id.startsWith("draft:") ? "Write the first message." : conv ? "No messages here yet." : "Loading…"}</div>}
        {shownRows.map((row) => <MessageRow key={row.key} app={app} row={row} n={n} />)}
        {conv && <LiveTurn app={app} convId={conv.id}>
          {unsent.map((row) => row.kind === "dictating" ? <DictatingRow key={row.key} text={row.text} typed={row.typed} step /> : <MessageRow key={row.key} app={app} row={row} n={n} />)}
        </LiveTurn>}
      </div>
      {toStart && (
        <div class="tostart">
          <button class="iconbtn" title="To the start of the reply" aria-label="To the start of the reply" data-testid="to-start"
            onClick={() => {
              const el = scroller.current, at = el && askedAbove(el);
              if (!el || !at) return;
              stick.current = false;
              app.convHeld = true;
              el.scrollTo({ top: el.scrollTop + at.getBoundingClientRect().top - el.getBoundingClientRect().top - 8, behavior: "smooth" });
            }}><ChevronUp size={16} /></button>
        </div>
      )}
    </div>
  );
}
