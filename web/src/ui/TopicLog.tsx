// Topic change log dialog: what changed, when and by whom, newest first.
import { useEffect, useState } from "preact/hooks";
import type { LogEntry } from "@protocol";
import { stamp } from "../model/fmt.ts";
import { useApp } from "./hooks.ts";
import { PathText } from "./parts.tsx";
import { NAMES, show } from "./TopicSettings.tsx";

const ACTIONS: Record<string, string> = { create: "created", rename: "renamed", set: "set", lock: "locked", unlock: "unlocked", move: "moved", close: "closed", reopen: "reopened", promote: "made from a conversation" };

/** The topic log: what changed, when and by whom, newest first. */
export function TopicLog(props: { topicId: string }) {
  const app = useApp();
  const t = app.store.topics.get(props.topicId);
  const [entries, setEntries] = useState<LogEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    app.requests.topicLog(props.topicId).then(setEntries).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, [props.topicId, t?.seq]);
  const now = app.store.serverNow();
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Topic log">
        <div class="pickertitle">Topic log</div>
        <div class="dialoghead">{t && <PathText path={app.tree.path(t.id)} />}</div>
        <div class="settingslist log">
          {error ? <div class="empty">{error}</div> : entries === null ? <div class="empty">Loading…</div> : entries.length === 0 ? <div class="empty">Nothing has changed yet.</div>
            : entries.map((e, i) => (
              <div class="logentry" key={i}>
                <span class="meta">{stamp(e.at, now, app.store.skew)}</span>
                <span class="what">
                  <b>{ACTIONS[e.action] ?? e.action}</b>
                  {e.key && <> {NAMES[e.key] ?? e.key}</>}
                  {(e.before !== null || e.after !== null) && e.action !== "lock" && e.action !== "unlock" && (
                    <span class="change">{e.before !== null && <><s>{show(e.before)}</s> → </>}{show(e.after)}</span>
                  )}
                </span>
                <span class="meta">{e.actor}</span>
              </div>
            ))}
        </div>
        <div class="dialogfoot"><span class="meta">Newest first<span class="keyhint"> · Esc closes</span></span><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}
