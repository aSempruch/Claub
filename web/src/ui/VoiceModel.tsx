// The voice model picker: the model a conversation's calls run on, or (the call button held) the model to call on now.
import { useEffect } from "preact/hooks";
import { modelChoiceFor, pickOrFollow } from "../model/modelinfo.ts";
import { useApp } from "./hooks.ts";
import { ModelChoices } from "./ModelChoices.tsx";

/**
 * The same model pills as "Model and effort", for calls (no effort: a voice copy runs at medium). From the
 * conversation menu each click applies at once and the dashed pill (the topic's voice model) goes back to it. Held
 * from the call button (`call`), a click is the choice: the call starts on that model, which stays the
 * conversation's voice model (2.36); the dashed pill calls on the topic's.
 */
export function VoiceModel(props: { target: { conversationId: string } | { topicId: string }; call: boolean }) {
  const app = useApp();
  const { target, call } = props;
  useEffect(() => {
    const keys = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); app.closeOverlay(); } };
    window.addEventListener("keydown", keys, true);
    return () => window.removeEventListener("keydown", keys, true);
  }, []);
  const conv = "conversationId" in target ? app.store.conversations.get(target.conversationId) : undefined;
  if ("conversationId" in target && !conv) return null;
  const topicId = conv?.topic_id ?? ("topicId" in target ? target.topicId : "");
  const topicModel = app.topicVoiceModel(topicId);
  const topicChoice = modelChoiceFor(app.models, topicModel);
  const own = conv?.voice_model_override ?? null;
  const shown = (own && (modelChoiceFor(app.models, own) ?? own)) || topicChoice;
  const pick = (v: string) => {
    if (!call) {
      const next = pickOrFollow(v, topicChoice, shown === v);
      if (next === own || !conv) return;
      return app.run(() => app.requests.patchConversation(conv.id, { voice_model_override: next }));
    }
    app.closeOverlay();
    if (v !== topicChoice) return app.startCall(target, v);
    // The topic's: the call follows it again, so the conversation's own goes first.
    if (conv && own) return app.run(async () => {
      await app.requests.patchConversation(conv.id, { voice_model_override: null });
      app.startCall(target);
    });
    app.startCall(target);
  };
  const title = call ? "Call on" : "Voice model";
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog prompt-dialog model-effort voice-model" role="dialog" aria-label={title}>
        <div class="pickertitle">{title}</div>
        <div class="draft-models">
          <ModelChoices current={shown} topic={topicChoice} onPick={pick} />
        </div>
        {!topicChoice && <div class="meta">Without one of its own, a call runs on {topicModel ?? "the instance's voice model"}.</div>}
        <div class="dialogfoot">
          <span class="meta">{call ? "Pick a model to call on it · " : ""}Dashed: the topic's · Esc closes</span><span class="grow" />
          <button class="pill" onClick={() => { app.overlay = null; app.voiceModelPrompt(target, call); app.redraw(); }}>Other model…</button>
          {call
            ? <button class="pill primary" onClick={() => { app.closeOverlay(); app.startCall(target); }}>Call</button>
            : <button class="pill primary" onClick={() => app.closeOverlay()}>Done</button>}
        </div>
      </div>
    </div>
  );
}
