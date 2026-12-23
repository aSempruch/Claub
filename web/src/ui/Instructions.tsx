// Topic instructions (`TOPIC.md`) editor dialog: size cap, ETag saving and conflict resolution.
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { ApiError, NetworkError } from "../data/api.ts";
import { useApp } from "./hooks.ts";
import { PathText } from "./parts.tsx";

const CAP = 4096;
const bytes = (text: string) => new TextEncoder().encode(text).length;
const kb = (n: number) => (n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`);

type Editing =
  | { step: "loading" }
  | { step: "failed"; message: string }
  | { step: "edit"; base: string; etag: string | null; cap: number; saving: boolean; error: string | null }
  | { step: "conflict"; theirs: string; etag: string | null; cap: number };

/** A topic's instructions (`TOPIC.md`): plain text, its size against the cap, saved with `If-Match`. */
export function Instructions(props: { topicId: string }) {
  const app = useApp();
  const t = app.store.topics.get(props.topicId);
  const [state, setState] = useState<Editing>({ step: "loading" });
  const [text, setText] = useState("");
  const [leaving, setLeaving] = useState(false);
  const box = useRef<HTMLTextAreaElement>(null);
  const load = () => {
    setState({ step: "loading" });
    app.requests.getInstructions(props.topicId).then((r) => {
      setText(r.text);
      setState({ step: "edit", base: r.text, etag: r.etag, cap: r.overCap ?? CAP, saving: false, error: null });
    }).catch((e) => setState({ step: "failed", message: e instanceof Error ? e.message : String(e) }));
  };
  useEffect(load, [props.topicId]);
  const keep = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    // The keys stay in the dialog: the text when editing, the choice when it changed underneath.
    if (state.step === "edit" && !state.saving) box.current?.focus();
    if (state.step === "conflict") keep.current?.focus();
  }, [state.step]);

  const save = (mine: string, etag: string | null, base: string, cap: number) => {
    setState({ step: "edit", base, etag, cap, saving: true, error: null });
    app.requests.putInstructions(props.topicId, mine, etag).then((r) => {
      setText(r.text);
      setState({ step: "edit", base: r.text, etag: r.etag, cap: r.overCap ?? CAP, saving: false, error: null });
      app.say("Instructions saved.");
    }).catch(async (e) => {
      if (e instanceof ApiError && e.status === 412) {
        // Changed underneath: show both, and let him choose.
        try {
          const now = await app.requests.getInstructions(props.topicId);
          setState({ step: "conflict", theirs: now.text, etag: now.etag, cap: now.overCap ?? CAP });
        } catch (again) {
          setState({ step: "edit", base, etag, cap, saving: false, error: again instanceof Error ? again.message : String(again) });
        }
        return;
      }
      const message = e instanceof ApiError && e.status === 413 ? `Too large: ${e.message}` : e instanceof NetworkError ? "Offline. Saving needs a connection." : e instanceof Error ? e.message : String(e);
      setState({ step: "edit", base, etag, cap, saving: false, error: message });
    });
  };

  const dirty = state.step === "edit" && text !== state.base;
  const close = () => {
    if ((dirty || state.step === "conflict") && !leaving) return setLeaving(true);
    app.closeOverlay();
  };
  const n = bytes(text);
  const baseBytes = state.step === "edit" ? bytes(state.base) : 0;
  const cap = state.step === "edit" || state.step === "conflict" ? state.cap : CAP;
  // The server refuses a text over the cap, or one that grows a file already over it.
  const tooBig = n > cap && n > baseBytes;
  const keys = (e: KeyboardEvent) => {
    if (e.isComposing) return;
    if (e.key === "Escape" || (e.ctrlKey && e.key === "[")) {
      e.preventDefault();
      e.stopPropagation();
      close();
    } else if ((e.ctrlKey && e.key === "s") || (e.ctrlKey && e.key === "Enter")) {
      e.preventDefault();
      if (state.step === "edit" && dirty && !tooBig && !state.saving) save(text, state.etag, state.base, state.cap);
    } else setLeaving(false);
  };
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) close(); }}>
      <div class="dialog editor" role="dialog" aria-label="Topic instructions" onKeyDown={keys}>
        <div class="pickertitle">Instructions · TOPIC.md</div>
        <div class="dialoghead">{t && <PathText path={app.tree.path(t.id)} />}<span class="grow" />
          <span class="meta">What the agent reads first in this topic and every topic below it</span></div>
        {state.step === "loading" && <div class="empty">Loading…</div>}
        {state.step === "failed" && <div class="empty">{state.message}</div>}
        {state.step === "edit" && (
          <>
            <textarea ref={box} class="mdtext" value={text} spellcheck={false} aria-label="TOPIC.md" placeholder="No instructions yet. Write what the agent should know or do in this topic."
              onInput={(e) => { setText((e.target as HTMLTextAreaElement).value); setLeaving(false); }} readOnly={state.saving} />
            <div class="editorstate">
              <span class={"size" + (tooBig ? " over" : n > cap ? " warn" : "")}>{kb(n)} of {kb(cap)}</span>
              {n > cap && !tooBig && <span class="meta">over the cap already: it can be edited, not grown</span>}
              {tooBig && <span class="danger">{baseBytes > cap ? "Larger than it was, and it is already over the cap." : `Over the ${kb(cap)} cap: the agent reads at most that much.`}</span>}
              {state.error && <span class="danger" role="alert">{state.error}</span>}
              {state.saving && <span class="meta">saving…</span>}
            </div>
          </>
        )}
        {state.step === "conflict" && (
          <div class="conflict" role="alert">
            <p>Someone changed the instructions while you were editing. Choose which to keep.</p>
            <div class="sides">
              <div><div class="pickertitle">On the server now</div><pre data-side="theirs">{state.theirs || "(empty)"}</pre></div>
              <div><div class="pickertitle">Yours</div><pre data-side="mine">{text || "(empty)"}</pre></div>
            </div>
          </div>
        )}
        <div class="dialogfoot">
          {leaving ? <span class="danger">{app.wide ? "Unsaved changes. Esc again discards them." : "Unsaved changes."}</span>
            : state.step === "conflict" ? <span class="meta">Keep yours replaces theirs; use theirs drops your edit</span>
            : <span class="meta keyhint">Ctrl-s saves · Esc closes</span>}
          <span class="grow" />
          {state.step === "conflict" ? (
            <>
              <button class="pill" onClick={() => { setText(state.theirs); setState({ step: "edit", base: state.theirs, etag: state.etag, cap: state.cap, saving: false, error: null }); }}>Use theirs</button>
              <button class="pill" onClick={() => { const mine = text; setState({ step: "edit", base: state.theirs, etag: state.etag, cap: state.cap, saving: false, error: null }); setText(mine); }}>Edit mine</button>
              <button ref={keep} class="pill primary" onClick={() => save(text, state.etag, state.theirs, state.cap)}>Keep mine</button>
            </>
          ) : (
            <>
              <button class="pill" onClick={() => (leaving ? app.closeOverlay() : close())}>{dirty ? (leaving ? "Discard" : "Cancel") : "Close"}</button>
              <button class="pill primary" disabled={state.step !== "edit" || !dirty || tooBig || state.saving} onClick={() => state.step === "edit" && save(text, state.etag, state.base, state.cap)}>Save</button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
