// One-line and multiline prompt dialogs (renames, Ask, custom model/effort input).
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { typedBack } from "../dictate/dictations.ts";
import type { Overlay } from "./app.ts";
import { DictationBar } from "./Dictation.tsx";
import { useApp } from "./hooks.ts";
import { Mic } from "./icons.tsx";
import { EffortChoices, ModelChoices } from "./ModelChoices.tsx";

export function Prompt(props: { overlay: Extract<Overlay, { kind: "prompt" }> }) {
  const app = useApp();
  const o = props.overlay;
  const [text, setText] = useState(o.value);
  const input = useRef<HTMLInputElement & HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    input.current?.focus();
    input.current?.select();
  }, []);
  const dictating = !!o.dictate && app.dictations.of(o.dictate)?.state.phase === "listening";
  // Text typed before a dictation that sent nothing comes back here, before what was typed since.
  useEffect(() => {
    if (o.dictate !== "ask" || app.askTyped === null) return;
    const back = app.askTyped;
    app.askTyped = null;
    setText((t) => typedBack(back, t));
  }, [app.draftsChanged]);
  const submitValue = (val: string) => {
    if (!val.trim()) return;
    app.overlay = null;
    o.submit(val.trim());
    app.redraw();
  };
  const submit = () => submitValue(text);
  const keys = (e: KeyboardEvent) => {
    if (e.isComposing) return;
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submit(); }
    else if (e.key === "Escape" || (e.ctrlKey && e.key === "[")) { e.preventDefault(); e.stopPropagation(); app.closeOverlay(); }
  };
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog prompt-dialog" role="dialog" aria-label={o.title}>
        <div class="pickertitle">{o.title}</div>
        {o.pickModel && (
          <ModelChoices
            current={o.value || null}
            onPick={(v) => submitValue(v)}
            clearLabel={o.clearLabel}
            onClear={o.clearLabel ? () => submitValue("-") : undefined}
          />
        )}
        {o.pickEffort && (
          <EffortChoices
            current={o.value || null}
            onPick={(v) => submitValue(v)}
            clearLabel={o.clearLabel}
            onClear={o.clearLabel ? () => submitValue("-") : undefined}
          />
        )}
        {dictating ? <DictationBar app={app} box={o.dictate!} /> : o.multiline
          ? <textarea ref={input} rows={3} value={text} placeholder={o.placeholder} onInput={(e) => setText((e.target as HTMLTextAreaElement).value)} onKeyDown={keys} />
          : <input ref={input} value={text} placeholder={o.placeholder} spellcheck={false} onInput={(e) => setText((e.target as HTMLInputElement).value)} onKeyDown={keys} />}
        <div class="dialogfoot">
          <span class="meta keyhint">Enter: {o.action.toLowerCase()} · Esc cancels</span><span class="grow" />
          <button class="pill" onClick={() => app.closeOverlay()}>Cancel</button>
          {o.dictate && app.can("dictate") && !dictating && (
            <button class="pill" disabled={app.dictations.starting} onClick={() => {
              if (app.dictate(o.dictate!, text)) setText(""); // what was typed is the start of the message
            }}><Mic size={14} /> Dictate</button>
          )}
          {!dictating && <button class="pill primary" disabled={!text.trim()} onClick={submit}>{o.action}</button>}
        </div>
      </div>
    </div>
  );
}
