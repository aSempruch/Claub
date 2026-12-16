// The Conversation: its messages, the running turn's live activity and reply, the message box.
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { ActivityItem, Attachment, Conversation, Message } from "@protocol";
import { backgroundTasks, ranFor, taskFullText, taskKind } from "../model/background.ts";
import { linkWhere, pinnedLinks, withoutLink } from "../model/pinned.ts";
import { activityLine, elapsed, stamp } from "../model/fmt.ts";
import { headerModel, modelChoiceFor, modelDefaultEffort, modelInfo, pickOrFollow, resolveDefaultEffort } from "../model/modelinfo.ts";
import type { App, ConvRow } from "./app.ts";
import { useApp, useLiveReply, useTick } from "./hooks.ts";
import { conversationMenu } from "./Home.tsx";
import { Back, Chevron, ChevronUp, EditIcon, FileDoc, Fold, Globe, Layers, More, Paperclip, Phone, Pin, Plug, Restart, Search, Send, Server, Spark, Terminal } from "./icons.tsx";
import { pastesFiles, sizeText } from "../model/attaching.ts";
import { DictatingRow, DictationBar, MicButton } from "./Dictation.tsx";
import { LiveThrottle, renderMarkdown } from "./markdown.ts";
import { SecretDock, SecretLine } from "./Secret.tsx";
import { EFFORT_LABELS, EffortChoices, ModelChoices } from "./ModelChoices.tsx";
import { inlineSteers, liveTurnShown, stepsSpanSeconds, toolCategory, turnSteers, withSteers } from "../model/steps.ts";
import { DeployChip, FilterLine, IconButton, PathText, RowShell, numbering, type Numbering } from "./parts.tsx";

function Markdown(props: { text: string }) {
  return <div class="md" dangerouslySetInnerHTML={{ __html: renderMarkdown(props.text) }} />;
}

/**
 * A reply as it is written. Rendering parses and sanitises the whole text, so it is done at most every
 * `LIVE_RENDER_MS` however fast the deltas come (a timer draws the newest text after the last one), and
 * not cached, since no prefix is shown again.
 */
function LiveMarkdown(props: { text: string }) {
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
  return <div class="md" dangerouslySetInnerHTML={{ __html: html }} />;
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
 * + shimmer on the step currently under way. A click on a tool row expands its full detail.
 * `steers` are messages Alan sent into the turn while it ran: each is drawn where it came in.
 */
function TurnSteps(props: { items: ActivityItem[]; running?: boolean; steers?: Message[] }) {
  const { items, running } = props;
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
          return <div class="step-steer" key={"s:" + m.id} data-steer><div class="bubble">{m.text}</div><div class="sendstate">joined the running turn</div></div>;
        }
        const { item, index: i } = entry;
        return item.kind === "narration"
          ? <div class={"step-narration" + (i === latest ? " latest" : "")} key={item.id}><Markdown text={(item.text ?? "").trim()} /></div>
          : <ToolStep key={item.id} item={item} now={!!running && i === items.length - 1} railTop={isTool(e - 1)} railBot={isTool(e + 1)} />;
      })}
    </div>
  );
}

function ToolStep(props: { item: ActivityItem; now: boolean; railTop: boolean; railBot: boolean }) {
  const [whole, setWhole] = useState(false);
  const { item, now, railTop, railBot } = props;
  const line = activityLine(item);
  const cls = "liveitem"
    + (item.subagent ? " sub" : "")
    + (railTop ? " rail-top" : "")
    + (railBot ? " rail-bot" : "")
    + (whole ? " whole" : "")
    + (now ? " now" : item.changing ? " changing" : "");
  return (
    <div class={cls} title={whole ? "Shorten" : "Show all of it"} onClick={(e) => { e.stopPropagation(); setWhole(!whole); }}>
      <span class="step-node" aria-hidden="true" />
      <span class="step-body">
        <span class="step-ico" aria-hidden="true"><ToolIcon item={item} /></span>
        <b class={now ? "shimmer" : undefined}>{line.label}</b>
        {item.remote && <span class="step-remote" title={`On ${item.remote}`}><Server />{item.remote}</span>}
        {item.subagent && <span class="step-sub">sub</span>}
        {line.detail && <span class="step-detail">{line.detail}</span>}
      </span>
    </div>
  );
}

/** A finished turn's tool activity: a compact surface capsule unfolding to its timeline steps. */
function ActivityFold(props: { app: App; message: Message }) {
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
      {open && a && <TurnSteps items={a.items} steers={turnSteers(props.app.store.messages.get(props.message.conversation_id) ?? [], props.message.turn_id)} />}
    </div>
  );
}

/** An agent's reply with a summary: the summary, and the full report folded under it. */
function SummarisedReply(props: { app: App; message: Message }) {
  const { app, message } = props;
  const open = app.reportOpen(message.id);
  return (
    <div class={"summarised" + (open ? " open" : "")} data-summarised>
      <div class="summary" onClick={(e) => { e.stopPropagation(); app.setReportOpen(message.id); }}>
        <Markdown text={message.summary!} />
      </div>
      <button class="fold report-fold" onClick={(e) => { e.stopPropagation(); app.setReportOpen(message.id); }}
        aria-expanded={open} title={open ? "Hide the full report (za)" : "Show the full report (za)"}>
        <Chevron open={open} size={12} /> {open ? "Hide the full report" : "Full report"}
      </button>
      {open && <div class="report"><Markdown text={message.text} /></div>}
    </div>
  );
}

/**
 * A message's files: a picture is a thumbnail that opens large in the page (Alan, 2026-12-13), anything else
 * (or a picture the browser cannot draw) a link to the file.
 */
function Attachments(props: { app: App; attachments: Attachment[] }) {
  const { app } = props;
  const [broken, setBroken] = useState<ReadonlySet<string>>(new Set());
  return (
    <div class="attachments">
      {props.attachments.map((a) => {
        const url = app.sync.api.url(`/attachments/${a.id}`);
        if (isPicture(a.mime) && !broken.has(a.id)) {
          return (
            <button key={a.id} class="thumb" aria-label={a.name} title={a.name}
              onClick={(e) => { e.stopPropagation(); app.overlay = { kind: "image", name: a.name, url }; app.redraw(); }}>
              <img src={url} alt={a.name} loading="lazy" onError={() => setBroken((b) => new Set(b).add(a.id))} />
            </button>
          );
        }
        return <a key={a.id} href={url} target="_blank" rel="noopener">{a.name}</a>;
      })}
    </div>
  );
}

const isPicture = (mime: string | undefined): boolean => !!mime && mime.startsWith("image/");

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
              <button class="link" onClick={() => app.sync.retrySend(o.client_id)}>Retry</button>
              <button class="link" onClick={() => app.sync.discardSend(o.client_id)}>Discard</button>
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
    body = <div class="bubblewrap">{(m.text || !m.attachments.length) && <div class="bubble">{m.text}</div>}{m.steered && <div class="sendstate">joined the running turn</div>}</div>;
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
      <div class="wake" title="Claub started this turn itself after a restart: a continuation the agent set before a deploy, or background tasks the restart ended.">
        <span class="rule" /><span class="label"><Restart size={13} />{m.text}</span><span class="rule" />
      </div>
    );
  } else if (m.kind === "secret") {
    body = <SecretLine app={app} message={m} />;
  } else if (m.role === "notice") {
    body = <div class="notice">{m.text}</div>;
  } else {
    const text = m.summary ? <SummarisedReply app={app} message={m} /> : <Markdown text={m.text} />;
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
 * While a turn runs: its timeline steps, the provisional reply as it streams, and the Shimmer
 * Frontier at the thread's foot (breathing four-point spark + shimmer label when queued or thinking
 * before/between tools; while a tool runs, its own rail node spins and shimmers).
 */
function LiveTurn(props: { app: App; convId: string; waiting: ConvRow[] }) {
  const { app } = props;
  useTick(1000);
  useLiveReply(app, props.convId);
  const conv = app.conversation(props.convId);
  const turn = app.store.liveTurn(props.convId);
  const [all, setAll] = useState(false);
  if (!liveTurnShown(conv, turn)) return null;
  const steps = turn?.items ?? [];
  const steers = inlineSteers(app.store.messages.get(props.convId) ?? [], conv, turn);
  const hidden = all ? 0 : Math.max(0, steps.length - LIVE_STEPS);
  const writing = !!turn?.text;
  const state = conv.run === "queued" ? "queued" : writing ? "writing" : "working";
  const since = conv.run_started_at ?? null;
  const statusLabel = state === "working" && since !== null ? `working · ${elapsed(app.store.serverNow() - since)}` : state;
  const entries = withSteers(steps.slice(hidden), steers);
  const lastEntry = entries[entries.length - 1];
  const toolActive = state === "working" && lastEntry?.kind === "item" && lastEntry.item.kind === "tool";
  const showFrontier = state === "queued" || (state === "working" && !toolActive);
  return (
    <div class="liveturn" data-live data-run={state} role="status" aria-label={statusLabel}>
      {(steps.length > 0 || steers.length > 0 || props.waiting.length > 0) && (
        <div class="livesteps">
          {hidden > 0 && <button class="earlier" onClick={(e) => { e.stopPropagation(); setAll(true); }}>{hidden} earlier step{hidden === 1 ? "" : "s"}</button>}
          <TurnSteps items={steps.slice(hidden)} steers={steers} running={state === "working"} />
          {props.waiting.map((w) => w.kind === "dictating" && <DictatingRow key={w.key} text={w.text} typed={w.typed} step />)}
        </div>
      )}
      {writing && <div class="agent provisional" aria-live="polite"><LiveMarkdown text={turn!.text} /><span class="caretblink" /></div>}
      {showFrontier && (
        <div class={"frontier" + (state === "queued" ? " queued" : "")} data-frontier>
          <Spark size={14} queued={state === "queued"} />
          <span class={"shimmer" + (state === "queued" ? " queued" : "")}>{state === "queued" ? "Queued…" : "Thinking…"}</span>
        </div>
      )}
    </div>
  );
}

/** "sent to Investing › Research": where Ask's router put a message, why, and Move to correct it. */
function RoutedLine(props: { app: App; convId: string }) {
  const { app, convId } = props;
  const note = app.store.routed.get(convId);
  const conv = app.conversation(convId);
  if (!note || !conv) return null;
  const path = app.pathOf(conv.topic_id);
  const moved = conv.topic_id !== note.routed.topic_id;
  return (
    <div class="routed" role="status" data-routed>
      <span class="meta">{moved ? "moved to" : "sent to"}</span>
      <PathText path={path.length ? path : conv.topic_path} onOpen={(t) => app.goToTopic(t)} />
      {!moved && <span class="reason">{note.routed.continued ? "continues this conversation" : "a new conversation"} · {note.routed.reason}</span>}
      <span class="grow" />
      <button class="pill small" title="Move to another topic (Space c m)" onClick={() => app.act("conversation-move", null, { convId })}>Move</button>
      <button class="link" aria-label="Dismiss" title="Dismiss" onClick={() => { app.store.routed.delete(convId); app.redraw(); }}>×</button>
    </div>
  );
}

/**
 * The model its next turn runs on and how full its context is (2.17), plus its effort override (2.23) or the
 * default effort its own model brought (2.27). A button: it opens the Model and effort dialog.
 */
function ModelInfo({ app, conv, topicModel }: { app: App; conv: Conversation; topicModel?: string | null }) {
  const { model, pct, level } = modelInfo(conv, topicModel);
  const effort = conv.effort_override ?? (conv.model_override ? modelDefaultEffort(conv.model_override, app.store.settings?.model_efforts) : null);
  if (model === null && pct === null && effort === null) return null;
  const effortText = effort ? (EFFORT_LABELS[effort] ?? effort) : null;
  const rawModel = headerModel(conv.model_override, conv.model, topicModel);
  return (
    <button class="modelinfo" data-testid="model-info" onClick={() => app.act("conversation-model-effort", null, { convId: conv.id })}
      title={`${rawModel || "Model unknown"}${effort ? ` · effort: ${effort}` : ""}${pct === null ? "" : ` · ${pct}% of the context window in use`} · click to change the model and effort`}>
      {model !== null && <span class="m">{model}</span>}
      {effortText !== null && <span class="m">{effortText}</span>}
      {pct !== null && <span class={"pct " + level}>{pct}%</span>}
    </button>
  );
}

/** The links its agent pinned (2.13) under the title: each opens in a new tab; × unpins it. */
function PinnedLinks(props: { app: App; conv: Conversation }) {
  const { app, conv } = props;
  const links = pinnedLinks(conv);
  if (links.length === 0) return null;
  const unpin = (url: string) => app.run(() => app.sync.patchConversation(conv.id, { pinned_links: withoutLink(links, url) }));
  return (
    <nav class="pinnedlinks" aria-label="Pinned links">
      {links.map((l) => (
        <span key={l.url} class="pinlink">
          <a href={l.url} target="_blank" rel="noopener noreferrer" title={`${l.title} · ${linkWhere(l.url, location.origin)}`}>
            <Pin size={11} /><span class="t">{l.title}</span>
          </a>
          <button class="x" aria-label={`Unpin ${l.title}`} title="Unpin" onClick={() => unpin(l.url)}>×</button>
        </span>
      ))}
    </nav>
  );
}

/** Files dragged over a conversation with a message box (not a closed one). */
function canDrop(app: App, id: string, e: DragEvent): boolean {
  if (!e.dataTransfer?.types.includes("Files")) return false;
  return !app.conversation(id)?.closed;
}

function MessageBox(props: { app: App; convId: string }) {
  const { app, convId } = props;
  const conv = app.conversation(convId);
  const [text, setText] = useState(app.store.drafts.get(convId) ?? "");
  const box = useRef<HTMLTextAreaElement>(null);
  // The app changes the saved draft itself when a dictation takes the box's text or gives it back.
  useEffect(() => setText(app.store.drafts.get(convId) ?? ""), [convId, app.draftsChanged]);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 220) + "px";
  }, [text, convId]);
  useLayoutEffect(() => {
    if (!app.wantBox || !box.current) return;
    app.wantBox = false;
    box.current.focus();
  });
  const running = !!conv && conv.run !== "idle";
  const beam = !conv || conv.run === "idle" ? "idle" : conv.run === "queued" ? "queued" : app.store.liveTurn(convId)?.text ? "writing" : "working";
  const files = useRef<HTMLInputElement>(null);
  const picked = app.attaching.of(convId);
  const sendable = app.canSend(convId, text);
  const send = () => {
    if (!sendable) return;
    app.sendFromBox(text);
    setText("");
  };
  if (conv?.closed) {
    return (
      <div class="composer closed">
        <span>Its topic is closed.</span>
        <button class="pill" onClick={() => app.act("topic-close", null, { topicId: conv.topic_id })}>Reopen the topic</button>
      </div>
    );
  }
  // Files a dictation sends (picked before its Stop and send) still show, but are not this box's to send.
  const own = picked.filter((p) => p.owner === undefined).length;
  const stop = running && !text.trim() && own === 0;
  const listening = app.dictations.of(convId)?.state.phase === "listening";
  const chips = picked.length > 0 && (
    <div class="picked" aria-label="Files to send">
      {picked.map((p) => (
        <span key={p.key} class={"pickedfile " + p.state} title={p.error ?? `${p.name} · ${sizeText(p.size)}`}>
          <Paperclip size={11} /><span class="t">{p.name}</span>
          <span class="meta">{p.state === "uploading" ? "uploading…" : p.state === "failed" ? `not uploaded: ${p.error}` : sizeText(p.size)}</span>
          <button class="x" aria-label={`Remove ${p.name}`} title="Remove" onClick={() => app.attaching.remove(convId, p.key)}>×</button>
        </span>
      ))}
    </div>
  );
  // Files picked while a dictation listens go with its words (2026-12-10).
  const attach = (
    <>
      <input ref={files} type="file" multiple hidden data-testid="attach-input"
        onChange={(e) => {
          const el = e.target as HTMLInputElement;
          if (el.files?.length) app.attaching.add(convId, el.files);
          el.value = "";
          box.current?.focus();
        }} />
      <button class="attachbtn" aria-label="Attach files" title="Attach files (or paste, or drop them here)" onClick={() => files.current?.click()}>
        <Paperclip size={16} />
      </button>
    </>
  );
  if (listening) {
    return (
      <div class="composerwrap">
        {chips}
        <DictationBar app={app} box={convId} attach={attach} />
        <PasteFiles app={app} box={convId} />
      </div>
    );
  }
  // The mic takes send's place while there is nothing to send (beside Stop while a turn runs), and stands
  // beside send otherwise: the dictated words go after the typed text, with the files (2026-12-10).
  const mic = app.can("dictate");
  return (
    <div class="composerwrap">
    {chips}
    <div class={"composer" + (beam !== "idle" ? " beam-" + beam : "")} data-beam={beam}>
      {attach}
      <textarea
        id="message-box" ref={box} rows={1} value={text} placeholder="Message" aria-label="Message"
        onInput={(e) => {
          const v = (e.target as HTMLTextAreaElement).value;
          setText(v);
          app.store.setDraft(convId, v);
        }}
        onFocus={() => { if (app.pane !== "conv") { app.pane = "conv"; app.redraw(); } else app.redraw(); }}
        onBlur={() => app.redraw()}
        onPaste={(e) => {
          const data = e.clipboardData;
          const list = data?.files;
          if (!list?.length || !pastesFiles(data!.getData("text/plain"), [...list].map((f) => f.name))) return;
          e.preventDefault();
          app.attaching.add(convId, list);
        }}
        onKeyDown={(e) => {
          if (e.isComposing) return;
          // On a touch screen without a keyboard's Shift, Return is a new line and the send button sends.
          if (e.key === "Enter" && !e.shiftKey && !touchTyping(app)) {
            e.preventDefault();
            send();
          } else if (e.key === "Escape" || (e.ctrlKey && (e.key === "[" || e.key === "k"))) {
            e.preventDefault();
            e.stopPropagation();
            box.current?.blur();
          } else if (e.ctrlKey && e.key === "c" && box.current?.selectionStart === box.current?.selectionEnd) {
            e.preventDefault();
            app.act("stop");
          }
        }}
      />
      {(stop || !mic || !!text.trim() || own > 0) && (
        <button class={"sendbtn" + (stop ? " stop" : "")} aria-label={stop ? "Stop" : "Send"} title={stop ? "Stop (Ctrl-c)" : "Send (Enter)"}
          disabled={!stop && !sendable} onClick={() => (stop ? app.act("stop") : send())}>
          {stop ? <span class="square" /> : <Send size={16} />}
        </button>
      )}
      {mic && <MicButton app={app} box={convId} />}
    </div>
    </div>
  );
}

/** While a dictation listens there is no message box to paste into: a paste of files anywhere attaches them to it. */
function PasteFiles(props: { app: App; box: string }) {
  const { app, box } = props;
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      const data = e.clipboardData;
      const list = data?.files;
      if (!list?.length || !pastesFiles(data!.getData("text/plain"), [...list].map((f) => f.name))) return;
      e.preventDefault();
      app.attaching.add(box, list);
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
  }, [app, box]);
  return null;
}

/** A narrow window on a touch screen (a phone): typing there is on the on-screen keyboard. */
function touchTyping(app: App): boolean {
  return !app.wide && typeof matchMedia === "function" && matchMedia("(pointer: coarse)").matches;
}

/** What the agent runs in the background (2.12), above the message box: each task's kind, words and time so far;
 * a click expands the task to its whole command or prompt (2.34), in a box of at most a third of the window that
 * scrolls, so a long subagent prompt cannot push the conversation away. */
function BackgroundStrip(props: { app: App; conv: Conversation | undefined }) {
  const tasks = backgroundTasks(props.conv);
  const [open, setOpen] = useState<string | null>(null);
  useTick(1000, tasks.length > 0);
  if (tasks.length === 0) return null;
  const now = props.app.store.serverNow();
  return (
    <div class="bgtasks" role="status" aria-label="Running in the background">
      <div class="bghead"><span class="mark running" /><span class="meta">In the background</span></div>
      {tasks.map((t) => {
        const expanded = open === t.id;
        const full = taskFullText(t);
        return (
          <div key={t.id} class={"bgitem" + (expanded ? " open" : "")}>
            <button class="bgtask" aria-expanded={expanded} title={expanded ? "Hide what it runs" : "Show what it runs"}
              onClick={() => setOpen(expanded ? null : t.id)}>
              <span class="chip">{taskKind(t.kind)}</span>
              <span class="desc">{t.description}</span>
              <span class="meta">{ranFor(now - t.started_at)}</span>
            </button>
            {expanded && <pre class="bgfull">{full}</pre>}
          </div>
        );
      })}
    </div>
  );
}

/**
 * Where a draft conversation starts and the model it runs on: its topic's `start_dir` and `model` (or the
 * server's defaults) unless it names its own.
 */
function DraftOwn(props: { app: App; draftId: string }) {
  const { app, draftId } = props;
  const resolved = app.store.topics.get(draftId.slice(6))?.resolved;
  const startDir = resolved?.start_dir?.value;
  const model = resolved?.model?.value;
  const chosenModel = app.draftModels.get(draftId) ?? "";
  const chosenEffort = app.draftEfforts.get(draftId) ?? "";
  const defaultEffort = resolveDefaultEffort({
    draftModel: chosenModel,
    topicModel: typeof model === "string" ? model : null,
    resolvedEffort: resolved?.effort,
    modelEfforts: app.store.settings?.model_efforts,
  });
  // With no choice of its own, what it will run on shows chosen; that default is dashed, and clicking it follows the topic.
  const topicChoice = modelChoiceFor(app.models, typeof model === "string" ? model : null);
  const shownModel = chosenModel.trim() || topicChoice;
  const shownEffort = chosenEffort || defaultEffort;
  return (
    <>
      <label class="startsin">
        <span class="meta">Starts in</span>
        <input key={draftId} defaultValue={app.startDirs.get(draftId) ?? ""} aria-label="Starts in" spellcheck={false}
          placeholder={typeof startDir === "string" ? startDir : "default"}
          onInput={(e) => app.startDirs.set(draftId, (e.target as HTMLInputElement).value)} />
      </label>
      <label class="startsin">
        <span class="meta">Model</span>
        <input value={chosenModel} aria-label="Model" spellcheck={false}
          placeholder={typeof model === "string" ? model : "default"}
          onInput={(e) => {
            const v = (e.target as HTMLInputElement).value;
            if (v) app.draftModels.set(draftId, v); else app.draftModels.delete(draftId);
            app.redraw();
          }} />
      </label>
      <div class="draft-models">
        <ModelChoices
          current={shownModel}
          topic={topicChoice}
          onPick={(v) => {
            if (pickOrFollow(v, topicChoice, shownModel === v) === null) app.draftModels.delete(draftId);
            else if (app.draftModels.get(draftId) !== v) {
              app.draftModels.set(draftId, v);
              // A model with a default effort in Settings brings it along (2.27).
              if (modelDefaultEffort(v, app.store.settings?.model_efforts)) app.draftEfforts.delete(draftId);
            }
            app.redraw();
          }}
        />
      </div>
      <div class="startsin" aria-label="Effort">
        <span class="meta">Effort</span>
        <EffortChoices
          current={shownEffort}
          topic={defaultEffort}
          onPick={(v) => {
            if (pickOrFollow(v, defaultEffort, shownEffort === v) === null) app.draftEfforts.delete(draftId);
            else app.draftEfforts.set(draftId, v);
            app.redraw();
          }}
        />
      </div>
    </>
  );
}

/**
 * Alan's message that the reply at the top of [scroller] answers, when it is above the top edge or cut off by it;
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

export function ConversationPane() {
  const app = useApp();
  const id = app.convId;
  const scroller = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const lastId = useRef<string | null>(null);

  const thread = useRef<HTMLDivElement>(null);
  // A long reply's start, with Alan's message above it, is a tap away (mostly for the phone's small screen).
  const [toStart, setToStart] = useState(false);
  const checkStart = () => { const el = scroller.current; setToStart(!!el && askedAbove(el) !== null); };
  // Like a chat app: at the end, the view stays glued to it as messages, steps and the reply grow; scrolled up
  // (more than 40 px from the end), it stays put until Alan scrolls back down or sends a message.
  const follow = () => !app.seek && !app.convHeld;
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    if (lastId.current !== id || app.wantBottom) {
      lastId.current = id;
      app.wantBottom = false;
      stick.current = true;
    }
    if (stick.current && follow()) el.scrollTop = el.scrollHeight;
    checkStart();
  });
  // Growth that comes without a redraw (an image loading, a step unfolding) keeps the end in view too.
  useEffect(() => {
    const el = scroller.current, inner = thread.current;
    if (!el || !inner || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => { if (stick.current && follow()) el.scrollTop = el.scrollHeight; checkStart(); });
    ro.observe(inner);
    ro.observe(el);
    return () => ro.disconnect();
  }, [id]);
  useEffect(() => {
    app.sawConversation();
  });
  useEffect(() => {
    const saw = () => app.sawConversation();
    window.addEventListener("focus", saw);
    document.addEventListener("visibilitychange", saw);
    return () => {
      window.removeEventListener("focus", saw);
      document.removeEventListener("visibilitychange", saw);
    };
  }, [app]);

  if (!id) {
    return (
      <section class="pane conv empty" data-pane="conv" aria-label="Conversation">
        <div class="placeholder">
          <p>No conversation open.</p>
          <p class="meta">Enter opens the row under the cursor · Space shows every key</p>
        </div>
      </section>
    );
  }
  const conv = app.conversation(id);
  const rows = app.convRows();
  // Dictations still transcribing into a running turn wait at the foot of its steps, where they will join it.
  const live = liveTurnShown(conv, conv && app.store.liveTurn(conv.id));
  const waiting = rows.filter((r) => r.kind === "dictating");
  const shownRows = live && waiting.length ? rows.filter((r) => r.kind !== "dictating") : rows;
  const n = numbering(app, "conv");
  const topicId = app.convTopicId();
  const resolvedModel = app.store.topics.get(topicId ?? "")?.resolved?.model?.value;
  const topicModel = typeof resolvedModel === "string" ? resolvedModel : null;
  const path = conv?.topic_path.length ? conv.topic_path : app.pathOf(topicId);
  const pending = id.startsWith("new:") ? app.store.outbox.find((o) => o.client_id === id.slice(4)) : undefined;
  const routing = pending?.kind === "route";
  const title = conv ? conv.title : id.startsWith("draft:") ? "New conversation" : pending?.text.slice(0, 60) ?? "New conversation";

  return (
    <section class={"pane conv" + (app.pane === "conv" ? " focused" : "")} data-pane="conv" aria-label="Conversation"
      onDragOver={(e) => { if (canDrop(app, id, e)) e.preventDefault(); }}
      onDrop={(e) => {
        if (!canDrop(app, id, e) || !e.dataTransfer?.files.length) return;
        e.preventDefault();
        app.attaching.add(id, e.dataTransfer.files);
        app.wantBox = true;
      }}>
      <header class="panehead convhead">
        {!app.wide && <IconButton label="Back" onClick={() => app.goBack()}><Back /></IconButton>}
        <div class="convtitle">
          <div class="pathline">{routing && !path.length
            ? <span class="meta">{app.store.conn === "online" ? "Ask · finding where it belongs…" : "Ask · routed when there is a connection"}</span>
            : <PathText path={path} onOpen={(t) => app.goToTopic(t)} />}</div>
          <div class="titleline">
            <h2>{title}</h2>
            <DeployChip app={app} c={conv} />
            {conv?.closed && <span class="chip">closed</span>}
            {conv && conv.trashed_at !== null && <span class="chip">trash</span>}
            {conv?.ephemeral && <span class="chip" title="Not in Recent; deleted a day after it goes quiet unless kept">ephemeral</span>}
            {conv?.ephemeral && <button class="pill small" data-keep onClick={() => app.run(() => app.sync.patchConversation(conv.id, { ephemeral: false }))}>Keep</button>}
          </div>
        </div>
        <span class="grow" />
        {conv && <ModelInfo app={app} conv={conv} topicModel={topicModel} />}
        {conv && app.canCall({ conversationId: conv.id }) && (
          <IconButton label="Call (Space v v)" onClick={() => app.act("call", null, { convId: conv.id })}><Phone size={16} /></IconButton>
        )}
        {conv && <IconButton label="Conversation menu" onClick={(e) => conversationMenu(app, e, conv.id)}><More size={16} /></IconButton>}
      </header>
      {conv && <RoutedLine app={app} convId={conv.id} />}
      {conv && <PinnedLinks app={app} conv={conv} />}
      <div class="scroller messages" data-scroller ref={scroller} role="listbox" aria-label="Messages"
        onScroll={(e) => {
          const el = e.currentTarget;
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
          if (stick.current) app.convHeld = false; // back at the end: follow it again
          checkStart();
        }}
        onWheel={() => app.stopGlide()} onTouchStart={() => app.stopGlide()}>
        <div class="thread" ref={thread}>
          {rows.length === 0 && !(conv && conv.run !== "idle") && !pending && <div class="empty">{id.startsWith("draft:") ? "Write the first message." : conv ? "No messages here yet." : "Loading…"}</div>}
          {shownRows.map((row) => <MessageRow key={row.key} app={app} row={row} n={n} />)}
          {conv && <LiveTurn app={app} convId={conv.id} waiting={live ? waiting : []} />}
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
      <FilterLine app={app} pane="conv" />
      <div class="thread boxwrap">
        {id.startsWith("draft:") && <DraftOwn app={app} draftId={id} />}
        <BackgroundStrip app={app} conv={conv} />
        <SecretDock app={app} convId={id} />
        <MessageBox app={app} convId={id} />
      </div>
    </section>
  );
}
