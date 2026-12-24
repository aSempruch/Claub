// Conversation model and effort picker dialog, opened from the conversation header or menu.
import { useEffect } from "preact/hooks";
import { modelChoiceFor, modelDefaultEffort, pickOrFollow, resolveDefaultEffort } from "../model/modelinfo.ts";
import { useApp } from "./hooks.ts";
import { EffortChoices, ModelChoices } from "./ModelChoices.tsx";

/**
 * A conversation's model and effort together (the header's model, or the menu's "Model and effort"): the same
 * pills as a new conversation's. Each click applies at once; the default's pill (dashed) goes back to the
 * topic's. A model with a default effort in Settings (2.27) brings it along: the conversation's own effort is
 * cleared in the same PATCH.
 */
export function ModelEffort(props: { convId: string }) {
  const app = useApp();
  const conv = app.store.conversations.get(props.convId);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); app.closeOverlay(); } };
    window.addEventListener("keydown", keys, true);
    return () => window.removeEventListener("keydown", keys, true);
  }, []);
  if (!conv) return null;
  const resolved = app.store.topics.get(conv.topic_id)?.resolved;
  const topicModel = typeof resolved?.model?.value === "string" ? resolved.model.value : null;
  const efforts = app.store.settings?.model_efforts;
  const topicChoice = modelChoiceFor(app.models, topicModel);
  const shownModel = (conv.model_override && (modelChoiceFor(app.models, conv.model_override) ?? conv.model_override)) || topicChoice;
  const defaultEffort = resolveDefaultEffort({ draftModel: conv.model_override, topicModel, resolvedEffort: resolved?.effort, modelEfforts: efforts });
  const shownEffort = conv.effort_override || defaultEffort;
  const patch = (p: { model_override?: string | null; effort_override?: string | null }) => app.run(() => app.requests.patchConversation(conv.id, p));
  return (
    <div class={"scrim" + (app.wide ? "" : " sheetscrim")} onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog prompt-dialog model-effort" role="dialog" aria-label="Model and effort">
        <div class="pickertitle">Model and effort</div>
        <div class="draft-models">
          <ModelChoices current={shownModel} topic={topicChoice} localOnly={app.store.topics.get(conv.topic_id)?.private === true} onPick={(v) => {
            const own = pickOrFollow(v, topicChoice, shownModel === v);
            if (own === (conv.model_override ?? null)) return; // already its model: its effort stays
            const paired = own !== null && modelDefaultEffort(own, efforts) !== null && !!conv.effort_override;
            patch(paired ? { model_override: own, effort_override: null } : { model_override: own });
          }} />
        </div>
        <div class="startsin" aria-label="Effort">
          <span class="meta">Effort</span>
          <EffortChoices current={shownEffort} topic={defaultEffort} onPick={(v) => patch({ effort_override: pickOrFollow(v, defaultEffort, shownEffort === v) })} />
        </div>
        <div class="dialogfoot">
          <span class="meta">Dashed: the default (the topic's, or the model's effort)<span class="keyhint"> · Esc closes</span></span><span class="grow" />
          <button class="pill" onClick={() => { app.overlay = null; app.act("conversation-model", null, { convId: conv.id }); app.redraw(); }}>Other model…</button>
          <button class="pill primary" onClick={() => app.closeOverlay()}>Done</button>
        </div>
      </div>
    </div>
  );
}
