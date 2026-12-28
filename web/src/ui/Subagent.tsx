// Subagents (2.35) in the conversation that started them: each one's `subagent` notice is a card (what it does,
// its model, where it is, the first line of its last reply), and a click opens its transcript read-only, read
// again every few seconds while it runs.
import { useEffect, useState } from "preact/hooks";
import type { Message, Subagent, SubagentTranscript } from "@protocol";
import { ApiError } from "../data/api.ts";
import { modelName, modelProvider } from "../model/modelinfo.ts";
import { stamp } from "../model/fmt.ts";
import { SUBAGENT_REFRESH_MS, SUBAGENT_WORDS, subagentIn, subagentOf, subagentRanFor } from "../model/subagent.ts";
import type { App } from "./app.ts";
import { useApp, useTick } from "./hooks.ts";
import { Agents, ModelMark } from "./icons.tsx";
import { Markdown } from "./parts.tsx";
import { TaskLive } from "./TaskLive.tsx";

/** Opens a subagent's transcript over the page, when the server can read one. */
export function openSubagent(app: App, convId: string, subagentId: string): void {
  if (!app.can("subagents")) return;
  app.overlay = { kind: "subagent", convId, subagentId };
  app.redraw();
}

/** The model a subagent runs on, named as people say it, with its provider's mark. */
function ModelChip(props: { model: string | null }) {
  if (!props.model) return null;
  const provider = modelProvider(props.model);
  return (
    <span class="chip modelchip" title={props.model}>
      {provider && <ModelMark provider={provider} size={12} />}{modelName(props.model)}
    </span>
  );
}

/** Where it is: a spinning mark while it runs, else a word; and how long it ran. */
function Status(props: { s: Subagent; now: number }) {
  const { s, now } = props;
  return (
    <span class={"sastatus " + s.status} data-status={s.status}>
      {s.status === "running" && <span class="mark running" />}
      <span class="word">{SUBAGENT_WORDS[s.status]}</span>
      <span class="meta"> · {subagentRanFor(s, now)}</span>
    </span>
  );
}

/** A `subagent` notice at its place in the list: the card; a plain note when it carries none. */
export function SubagentCard(props: { app: App; message: Message }) {
  const { app, message } = props;
  const s = subagentOf(message);
  useTick(1000, s?.status === "running");
  if (!s) return <div class="notice">{message.text}</div>;
  const can = app.can("subagents");
  const body = (
    <>
      <span class="sahead">
        <Agents size={14} />
        <b class="desc">{s.description}</b>
        <ModelChip model={s.model} />
        <span class="grow" />
        <Status s={s} now={app.store.serverNow()} />
      </span>
      {s.summary && <span class="sasummary">{s.summary}</span>}
    </>
  );
  if (!can) return <div class={"subagentcard " + s.status} data-subagent={s.id}>{body}</div>;
  return (
    <button type="button" class={"subagentcard " + s.status} data-subagent={s.id} title="Show what the subagent was told and said"
      onClick={(e) => { e.stopPropagation(); openSubagent(app, message.conversation_id, s.id); }}>
      {body}
    </button>
  );
}

/** A subagent's transcript, read-only: the card's newest state, the prompt and messages it was given, its replies. */
export function SubagentTranscriptView(props: { convId: string; subagentId: string }) {
  const app = useApp();
  const { convId, subagentId } = props;
  const [data, setData] = useState<SubagentTranscript | null>(null);
  const [gone, setGone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The card the feed brought is newer than the last read; the read stands in for one not in the list.
  const card = subagentIn(app.store.messages.get(convId) ?? [], subagentId) ?? data?.subagent ?? null;
  const running = !gone && (card === null || card.status === "running");
  useTick(1000, running);

  useEffect(() => {
    let live = true;
    const read = () => app.requests.subagent(convId, subagentId).then(
      (t) => { if (live) { setData(t); setError(null); } },
      (e) => {
        if (!live) return;
        if (e instanceof ApiError && e.status === 404) setGone(true);
        else setError(e instanceof Error ? e.message : String(e));
      },
    );
    void read();
    // While it runs, read it again every few seconds; once it ends, the read above (status changed) is the last.
    const timer = running ? setInterval(read, SUBAGENT_REFRESH_MS) : undefined;
    return () => { live = false; if (timer) clearInterval(timer); };
  }, [convId, subagentId, running, card?.status]);

  const now = app.store.serverNow();
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings subagentview" role="dialog" aria-label="Subagent">
        <div class="pickertitle">Subagent</div>
        {card && (
          <div class="dialoghead sahead">
            <b class="desc">{card.description}</b>
            <ModelChip model={card.model} />
            <span class="grow" />
            <Status s={card} now={now} />
          </div>
        )}
        <div class="settingslist satranscript" data-subagent-transcript>
          {gone ? <div class="empty">This subagent has expired: its transcript is no longer kept.</div>
            : data === null ? <div class="empty">{error ?? "Loading…"}</div>
            : data.messages.length === 0 ? <div class="empty">Nothing was said yet.</div>
            : data.messages.map((m) => (
              <div key={m.id} class={"samsg " + m.role} data-role={m.role}>
                <div class="meta">{m.role === "user" ? "Told" : "Said"} · {stamp(m.at, now, app.store.skew)}</div>
                {m.role === "user" ? <div class="bubble">{m.text}</div> : <Markdown app={app} text={m.text} />}
              </div>
            ))}
          {card?.status === "running" && <TaskLive app={app} convId={convId} task={{ id: subagentId, kind: "subagent" }} />}
          {!gone && data !== null && error && <div class="empty">{error}</div>}
        </div>
        <div class="dialogfoot">
          <span class="meta">{running ? "Read-only · updates while it runs" : "Read-only"}<span class="keyhint"> · Esc closes</span></span>
          <span class="grow" />
          <button class="pill" onClick={() => app.closeOverlay()}>Close</button>
        </div>
      </div>
    </div>
  );
}
