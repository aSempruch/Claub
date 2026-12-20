// Shared model and effort pill selectors, reused by prompts, drafts, topic settings and Settings.
import { useEffect, useState } from "preact/hooks";
import { modelProvider, shortModelLabel, visibleModels } from "../model/modelinfo.ts";
import { useApp } from "./hooks.ts";
import { ModelMark } from "./icons.tsx";

export const EFFORTS = ["low", "medium", "high", "xhigh", "max"] as const;
export const EFFORT_LABELS: Record<string, string> = { low: "Low", medium: "Med", high: "High", xhigh: "XHigh", max: "Max" };

/** Clickable effort-level pills, shared by conversation prompt, draft and topic settings. */
export function EffortChoices(props: { current: string | null; onPick: (value: string) => void; clearLabel?: string; onClear?: () => void; topic?: string | null }) {
  return (
    <span class="choices effort-choices">
      {props.clearLabel && props.onClear && (
        <button class="pill small" onClick={props.onClear}>{props.clearLabel}</button>
      )}
      {EFFORTS.map((level) => (
        <button
          key={level}
          class={"pill small" + (props.current === level ? " primary" : "") + (props.topic === level ? " topic" : "")}
          title={props.topic === level ? `${level} (the default)` : level}
          aria-pressed={props.current === level}
          onClick={() => props.onPick(level)}
        >
          {EFFORT_LABELS[level]}
        </button>
      ))}
    </span>
  );
}

/** Clickable model pills from `GET /models` (Claude, Gemini, `agy/…`, `local/…`), shared by conversation prompt, draft and
 *  topic settings. The pinned ones (2.24) show; the rest wait behind a "More" pill. Expanded, they scroll in a bounded
 *  box (`.model-choices.expanded`), since every model can be more than a screen holds. *localOnly* (a private machine's
 *  topic, 2.42) offers only the local models, all of them unless some are pinned. */
export function ModelChoices(props: { current: string | null; onPick: (value: string) => void; clearLabel?: string; onClear?: () => void; topic?: string | null; localOnly?: boolean }) {
  const app = useApp();
  useEffect(() => { void app.loadModels(); }, []);
  const [expanded, setExpanded] = useState(false);
  const list = props.localOnly ? localModels(app.models) : app.models;
  if (!list.length && !props.clearLabel) return null;
  const { shown, more } = visibleModels(list, props.current, expanded);
  const pins = list.some((m) => m.pinned);
  return (
    <span class={"choices model-choices" + (expanded ? " expanded" : "")}>
      {props.clearLabel && props.onClear && (
        <button class="pill small" onClick={props.onClear}>{props.clearLabel}</button>
      )}
      {shown.map((m) => (
        <button
          key={m.value}
          class={"pill small" + (props.current === m.value ? " primary" : "") + (props.topic === m.value ? " topic" : "")}
          title={`${m.label} (${m.value})${props.topic === m.value ? " · the topic's" : ""}`}
          aria-pressed={props.current === m.value}
          onClick={() => props.onPick(m.value)}
        >
          <ModelLabel option={m} />
        </button>
      ))}
      {pins && (more > 0 || expanded) && (
        <button class="pill small model-more" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {expanded ? "Fewer" : `More (${more})`}
        </button>
      )}
    </span>
  );
}

/** The local models of *list* (backend `local`, 2.42): what a private machine's topic may run on. */
export function localModels<M extends { backend: string }>(list: M[]): M[] {
  return list.filter((m) => m.backend === "local");
}

/** A model pill's label: its provider's mark (when known), then its short name. */
export function ModelLabel(props: { option: { value: string; label: string } }) {
  const provider = modelProvider(props.option.value);
  return <>{provider && <ModelMark provider={provider} />}{shortModelLabel(props.option)}</>;
}
