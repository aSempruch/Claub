// Strip of running background tasks (protocols 2.12 and 2.34), docked above the message box.
import { useState } from "preact/hooks";
import type { Conversation } from "@protocol";
import { backgroundTasks, ranFor, taskFullText, taskKind } from "../model/background.ts";
import type { App } from "./app.ts";
import { useTick } from "./hooks.ts";
import { openSubagent } from "./Subagent.tsx";
import { TaskLive } from "./TaskLive.tsx";

/** What the agent runs in the background (2.12), above the message box: each task's kind, words and time so far;
 * a click expands the task to its whole command or prompt (2.34), in a box of at most a third of the window that
 * scrolls, so a long subagent prompt cannot push the conversation away, and under it what the task does, live (2.51). */
export function BackgroundStrip(props: { app: App; conv: Conversation | undefined }) {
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
        // A Claub subagent (2.35) opens its transcript, as its card in the thread does.
        const transcript = t.kind === "subagent" && props.conv && props.app.can("subagents") ? props.conv.id : null;
        return (
          <div key={t.id} class={"bgitem" + (expanded ? " open" : "")}>
            <button class="bgtask" aria-expanded={transcript ? undefined : expanded}
              title={transcript ? "Show what the subagent was told and said" : expanded ? "Hide what it runs" : "Show what it runs"}
              onClick={() => transcript ? openSubagent(props.app, transcript, t.id) : setOpen(expanded ? null : t.id)}>
              <span class="chip">{taskKind(t.kind)}</span>
              <span class="desc">{t.description}</span>
              <span class="meta">{ranFor(now - t.started_at)}</span>
            </button>
            {expanded && <pre class="bgfull">{full}</pre>}
            {expanded && props.conv && <TaskLive app={props.app} convId={props.conv.id} task={t} />}
          </div>
        );
      })}
    </div>
  );
}
