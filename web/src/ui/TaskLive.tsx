// What a running background task does, live (2.51): a phone call's transcript, an agent's steps, a command's output.
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { BackgroundTask, BackgroundView } from "@protocol";
import { ApiError } from "../data/api.ts";
import { hasLive, lineTime, SPEAKER_WORDS, TASK_REFRESH_MS } from "../model/background.ts";
import type { App } from "./app.ts";
import { TurnSteps } from "./TurnActivity.tsx";

/** Read again every second or so while it is shown; null before the first read, from a server that has none, or
 * once the task ended. A read that fails keeps what was shown. */
function useTaskView(app: App, convId: string, taskId: string): BackgroundView | null {
  const [view, setView] = useState<BackgroundView | null>(null);
  const can = app.can("background_view");
  useEffect(() => {
    if (!can) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      let ended = false;
      try {
        const next = await app.requests.backgroundView(convId, taskId);
        if (live) setView(next);
      } catch (e) {
        ended = e instanceof ApiError && e.status === 404;
      }
      // The next read waits for this one, so a slow connection does not pile them up.
      if (live && !ended) timer = setTimeout(read, TASK_REFRESH_MS);
    };
    void read();
    return () => { live = false; clearTimeout(timer); };
  }, [app, can, convId, taskId]);
  return view;
}

/** The newest at the bottom, kept in view until the reader scrolls up.. */
export function TaskLive(props: { app: App; convId: string; task: Pick<BackgroundTask, "id" | "kind"> }) {
  const view = useTaskView(props.app, props.convId, props.task.id);
  const box = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    if (box.current && follow.current) box.current.scrollTop = box.current.scrollHeight;
  }, [view]);
  if (!view || !hasLive(view)) return null;
  return (
    <div class="bglive" ref={box} data-task-live={props.task.id} tabIndex={0} role="log" aria-label="Live"
      onScroll={(e) => { const b = e.currentTarget; follow.current = b.scrollHeight - b.scrollTop - b.clientHeight < 24; }}>
      {view.lines.map((line, i) => line.speaker === "event"
        ? <div key={i} class="callevent">{line.text}</div>
        : (
          <div key={i} class={"callline " + line.speaker}>
            <span class="meta">{SPEAKER_WORDS[line.speaker]} · {lineTime(line.at)}</span>
            <span class="said">{line.text}</span>
          </div>
        ))}
      {view.items.length > 0 && <TurnSteps app={props.app} items={view.items} running={view.running} />}
      {view.output !== null && <pre>{view.output || "No output yet."}</pre>}
      {view.status && <div class="livestatus"><span class="mark running" />{view.status}</div>}
    </div>
  );
}
