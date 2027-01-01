// Conversation top bar (path, title, status chips, model/context button, actions) and the routed-send banner.
import type { Conversation } from "@protocol";
import type { Outgoing } from "../data/db.ts";
import { headerModel, modelDefaultEffort, modelInfo, modelProvider } from "../model/modelinfo.ts";
import type { App } from "./app.ts";
import { conversationMenu } from "./Home.tsx";
import { Back, More, Phone, ModelMark } from "./icons.tsx";
import { EFFORT_LABELS } from "./ModelChoices.tsx";
import { WakeChip, IconButton, PathText } from "./parts.tsx";

/**
 * The model its next turn runs on and how full its context is (2.17), plus its effort override (2.23) or the
 * default effort its own model brought (2.27), its provider's mark in color before the name.
 * A button: it opens the Model and effort dialog.
 */
function ModelInfo({ app, conv, topicModel }: { app: App; conv: Conversation; topicModel?: string | null }) {
  const { model, pct, level } = modelInfo(conv, topicModel);
  const effort = conv.effort_override ?? (conv.model_override ? modelDefaultEffort(conv.model_override, app.store.settings?.model_efforts) : null);
  if (model === null && pct === null && effort === null) return null;
  const effortText = effort ? (EFFORT_LABELS[effort] ?? effort) : null;
  const rawModel = headerModel(conv.model_override, conv.model, topicModel);
  const provider = rawModel ? modelProvider(rawModel) : null;
  return (
    <button class="modelinfo" data-testid="model-info" onClick={() => app.act("conversation-model-effort", null, { convId: conv.id })}
      title={`${rawModel || "Model unknown"}${effort ? ` · effort: ${effort}` : ""}${pct === null ? "" : ` · ${pct}% of the context window in use`} · click to change the model and effort`}>
      {model !== null && provider !== null && <ModelMark provider={provider} size={12} />}
      {model !== null && <span class="m">{model}</span>}
      {effortText !== null && <span class="m">{effortText}</span>}
      {pct !== null && <span class={"pct " + level}>{pct}%</span>}
    </button>
  );
}

/**
 * The conversation pane's top bar: Back (narrow), topic path, title, status chips, call and menu. The model
 * info follows the path on its row (Alan, 2027-01-01).
 * On a phone the model info is a line of its own under the title, so the title has the row (Alan, 2026-12-19).
 * A part of the path starts a new conversation in its topic (Alan, 2026-12-16).
 */
export function ConversationHeader(props: { app: App; id: string; conv: Conversation | undefined; pending: Outgoing | undefined }) {
  const { app, id, conv, pending } = props;
  const topicId = app.convTopicId();
  const resolvedModel = app.store.topics.get(topicId ?? "")?.resolved?.model?.value;
  const topicModel = typeof resolvedModel === "string" ? resolvedModel : null;
  const path = conv?.topic_path.length ? conv.topic_path : app.pathOf(topicId);
  const routing = pending?.kind === "route";
  const title = conv ? conv.title : id.startsWith("draft:") ? "New conversation" : pending?.text.slice(0, 60) ?? "New conversation";
  return (
    <header class="panehead convhead">
      {!app.wide && <IconButton label="Back" class="back" onClick={() => app.goBack()}><Back /></IconButton>}
      <div class="convtitle">
        <div class="pathline">{routing && !path.length
          ? <span class="meta">{app.store.conn === "online" ? "Ask · finding where it belongs…" : "Ask · routed when there is a connection"}</span>
          : <PathText path={path} onOpen={(t) => app.draftConversation(t)} />}
          {conv && app.wide && <ModelInfo app={app} conv={conv} topicModel={topicModel} />}</div>
        <div class="titleline">
          <h2>{title}</h2>
          <WakeChip app={app} c={conv} />
          {conv?.closed && <span class="chip">closed</span>}
          {conv && conv.trashed_at !== null && <span class="chip">trash</span>}
          {conv?.ephemeral && <span class="chip" title="Not in Recent; deleted a day after it goes quiet unless kept">ephemeral</span>}
          {conv?.quiet && !conv.ephemeral && <span class="chip" title="Its topic is quiet: replies don't notify or badge, and it stays out of Recent">quiet</span>}
          {conv?.ephemeral && <button class="pill small" data-keep onClick={() => app.run(() => app.requests.patchConversation(conv.id, { ephemeral: false }))}>Keep</button>}
        </div>
        {conv && !app.wide && <ModelInfo app={app} conv={conv} topicModel={topicModel} />}
      </div>
      <span class="grow" />
      {conv && app.canCall({ conversationId: conv.id }) && (
        <IconButton label="Call (Space v v) · hold to pick its model" onClick={() => app.act("call", null, { convId: conv.id })} onHold={() => app.act("call-voice-model", null, { convId: conv.id })}><Phone size={16} /></IconButton>
      )}
      {conv && <IconButton label="Conversation menu" onClick={(e) => conversationMenu(app, e, conv.id)}><More size={16} /></IconButton>}
    </header>
  );
}

/** "sent to Investing › Research": where Ask's router put a message, why, and Move to correct it. */
export function RoutedLine(props: { app: App; convId: string }) {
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
