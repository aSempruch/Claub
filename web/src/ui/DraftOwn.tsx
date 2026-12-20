// Per-draft starting directory, model and effort controls, shown above the composer before the first send.
import { modelChoiceFor, modelDefaultEffort, pickOrFollow, resolveDefaultEffort } from "../model/modelinfo.ts";
import type { App } from "./app.ts";
import { EffortChoices, ModelChoices } from "./ModelChoices.tsx";

/**
 * Where a draft conversation starts and the model it runs on: its topic's `start_dir` and `model` (or the
 * server's defaults) unless it names its own.
 */
export function DraftOwn(props: { app: App; draftId: string }) {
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
          localOnly={app.store.topics.get(draftId.slice(6))?.private === true}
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
