// Dialog listing sends refused by the server (4xx), with Retry and Discard actions.
import { useEffect } from "preact/hooks";
import type { Outgoing } from "../data/db.ts";
import { useApp } from "./hooks.ts";

/**
 * The sends the server refused (4xx), each with where it was written, why, Retry and Discard. Its
 * conversation shows the same, but may be out of reach: a new conversation in a topic closed since.
 */
export function NotSent() {
  const app = useApp();
  const refused = app.store.outbox.filter((o) => o.state === "failed");
  useEffect(() => { if (!refused.length) app.closeOverlay(); }, [refused.length]);
  const place = (o: Outgoing) => {
    if (o.kind === "route") return "Ask";
    if (o.kind === "conversation") return `New conversation in ${o.topic_id ? app.store.topics.get(o.topic_id)?.title ?? "a topic" : "a topic"}`;
    const c = o.conversation_id ? app.store.conversations.get(o.conversation_id) : undefined;
    return c?.title || "A conversation";
  };
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Not sent">
        <div class="pickertitle">Not sent</div>
        <div class="settingslist">
          {refused.map((o) => (
            <div class="notsent" key={o.client_id}>
              <div class="meta">{place(o)}</div>
              {o.text && <div class="bubble">{o.text}</div>}
              <div class="sendstate danger">
                {o.error}
                <button class="link" onClick={() => app.outbox.retrySend(o.client_id)}>Retry</button>
                <button class="link" onClick={() => app.outbox.discardSend(o.client_id)}>Discard</button>
              </div>
            </div>
          ))}
        </div>
        <div class="dialogfoot"><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}
