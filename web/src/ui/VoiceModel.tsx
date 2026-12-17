// The voice model picker: the model and effort a conversation's calls run on, or (the call button held) the ones to
// call on now.
import { useEffect, useState } from "preact/hooks";
import { modelChoiceFor, pickOrFollow, VOICE_EFFORT } from "../model/modelinfo.ts";
import { useApp } from "./hooks.ts";
import { EffortChoices, ModelChoices } from "./ModelChoices.tsx";

/**
 * The same model and effort pills as "Model and effort", for calls. A call's effort defaults to medium (a voice copy
 * answers fast), the dashed effort pill. From the conversation menu each click applies at once and a dashed pill (the
 * topic's voice model, medium) goes back to it. Held from the call button (`call`), an effort click only chooses, and
 * a model click is the choice: the call starts on that model at the chosen effort, both kept as the conversation's
 * voice model and effort (2.36, 2.38); the dashed model pill calls on the topic's, and Call on the model shown.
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
  const ownEffort = conv?.voice_effort_override ?? null;
  // Held from the call button: the effort the call will run on, until a model pill or Call places it.
  const [chosenEffort, setChosenEffort] = useState<string>(ownEffort ?? VOICE_EFFORT);
  if ("conversationId" in target && !conv) return null;
  const topicId = conv?.topic_id ?? ("topicId" in target ? target.topicId : "");
  const topicModel = app.topicVoiceModel(topicId);
  const topicChoice = modelChoiceFor(app.models, topicModel);
  const own = conv?.voice_model_override ?? null;
  const shown = (own && (modelChoiceFor(app.models, own) ?? own)) || topicChoice;
  const shownEffort = call ? chosenEffort : ownEffort ?? VOICE_EFFORT;

  /** Places the call: on `model` (null: the topic's, the conversation's own cleared first) at the chosen effort. */
  const callOn = (model: string | null | undefined) => {
    app.closeOverlay();
    const clear: { voice_model_override?: null; voice_effort_override?: null } = {};
    if (model === null && own) clear.voice_model_override = null;
    // Back to medium, the default: the conversation follows it again rather than naming it.
    if (chosenEffort === VOICE_EFFORT && ownEffort) clear.voice_effort_override = null;
    const effort = chosenEffort === (ownEffort ?? VOICE_EFFORT) || chosenEffort === VOICE_EFFORT ? undefined : chosenEffort;
    if (conv && Object.keys(clear).length) return app.run(async () => {
      await app.requests.patchConversation(conv.id, clear);
      app.startCall(target, model ?? undefined, effort);
    });
    app.startCall(target, model ?? undefined, effort);
  };
  const pickModel = (v: string) => {
    if (call) return callOn(v === topicChoice ? null : v);
    const next = pickOrFollow(v, topicChoice, shown === v);
    if (next === own || !conv) return;
    return app.run(() => app.requests.patchConversation(conv.id, { voice_model_override: next }));
  };
  const pickEffort = (v: string) => {
    if (call) return setChosenEffort(v);
    const next = pickOrFollow(v, VOICE_EFFORT, shownEffort === v);
    if (next === ownEffort || !conv) return;
    return app.run(() => app.requests.patchConversation(conv.id, { voice_effort_override: next }));
  };
  const title = call ? "Call on" : "Voice model and effort";
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog prompt-dialog model-effort voice-model" role="dialog" aria-label={title}>
        <div class="pickertitle">{title}</div>
        <div class="draft-models">
          <ModelChoices current={shown} topic={topicChoice} onPick={pickModel} />
        </div>
        <div class="startsin" aria-label="Effort">
          <span class="meta">Effort</span>
          <EffortChoices current={shownEffort} topic={VOICE_EFFORT} onPick={pickEffort} />
        </div>
        {!topicChoice && <div class="meta">Without one of its own, a call runs on {topicModel ?? "the instance's voice model"}.</div>}
        <div class="dialogfoot">
          <span class="meta">{call ? "Pick an effort, then a model to call on it · " : ""}Dashed: the topic's model, medium · Esc closes</span><span class="grow" />
          <button class="pill" onClick={() => { app.overlay = null; app.voiceModelPrompt(target, call); app.redraw(); }}>Other model…</button>
          {call
            ? <button class="pill primary" onClick={() => callOn(undefined)}>Call</button>
            : <button class="pill primary" onClick={() => app.closeOverlay()}>Done</button>}
        </div>
      </div>
    </div>
  );
}
