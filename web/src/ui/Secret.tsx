// A secret request (2.18) in the conversation. While it waits, a card with a masked field, Save and Skip is
// docked above the message box, where it cannot be missed however far the list is scrolled; the notice at
// its place in the list is one line ("waiting — answer below"), and once the request closes, that line says
// how it ended and the card is gone. The value is read from the field when it is sent, the field is emptied
// at once, and it is kept nowhere else: no state, no draft, no outbox, no local copy, no log. It leaves the page
// encrypted for Claub (`model/sealing.ts`); when Claub's key is not the one this browser knows, the card asks first.
import { useEffect, useRef, useState } from "preact/hooks";
import type { Message, SecretState } from "@protocol";
import { isTyping } from "../keys/engine.ts";
import { SECRET_MAX, SECRET_WORDS, answerFailure, expiresIn, pendingSecrets, secretOf, valueProblem } from "../model/secret.ts";
import { fingerprint, keyChanged, trustKey, trustedKey } from "../model/sealing.ts";
import type { App } from "./app.ts";
import { useTick } from "./hooks.ts";
import { Eye, EyeOff, Lock } from "./icons.tsx";

/**
 * How requests answered from this page ended, until their messages say so: the state the answer (or a
 * refusal) gave and the refusal's words. The dock and the line in the list both read it. No values here.
 */
const closedHere = new Map<string, { state: SecretState; why: string | null }>();
const answeredHere = (id: string) => closedHere.get(id)?.state ?? null;

/** The notice at its place in the list: one line with the label and where the request stands. */
export function SecretLine(props: { app: App; message: Message }) {
  const { app, message } = props;
  const here = message.secret ? closedHere.get(message.secret.id) : undefined;
  const s = secretOf(message, app.store.serverNow(), here?.state);
  const pending = s?.state === "pending";
  useTick(1000, pending);
  if (!s) return <div class="notice">{message.text}</div>;
  if (pending) {
    return (
      <button type="button" class="secretline waiting" data-secret="waiting" title="Answer it in the card above the message box"
        onClick={(e) => {
          e.stopPropagation();
          document.querySelector<HTMLInputElement>(`.secretdock input[name="claub-secret-${s.id}"]`)?.focus();
        }}>
        <Lock size={12} /><b class="label">{s.label}</b><span class="dash">—</span><span class="state">waiting<span class="below"> · answer below</span></span>
      </button>
    );
  }
  return (
    <div class={"secretline " + s.state} data-secret={s.state}>
      <Lock size={12} /><b class="label">{s.label}</b><span class="dash">—</span><span class="state">{SECRET_WORDS[s.state]}</span>
      {here?.why && <span class="why">· {here.why}</span>}
    </div>
  );
}

/** Above the message box: the oldest request still waiting in the conversation, and how many wait. */
export function SecretDock(props: { app: App; convId: string }) {
  const { app, convId } = props;
  const waiting = pendingSecrets(app.store.messages.get(convId) ?? [], app.store.serverNow(), answeredHere);
  useTick(1000, waiting.length > 0);
  if (!waiting.length) return null;
  const first = waiting[0];
  return (
    <div class="secretdock" data-secret-dock>
      <SecretCard key={first.secret!.id} app={app} message={first} of={waiting.length} />
    </div>
  );
}

/** The fingerprint of a server key, once it is worked out. */
function useFingerprint(identity: string | null): string | null {
  const [text, setText] = useState<string | null>(null);
  useEffect(() => {
    let current = true;
    setText(null);
    if (identity) void fingerprint(identity).then((f) => { if (current) setText(f); }, () => {});
    return () => { current = false; };
  }, [identity]);
  return text;
}

function SecretCard(props: { app: App; message: Message; of: number }) {
  const { app, message, of } = props;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [shown, setShown] = useState(false);
  const [filled, setFilled] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  const s = message.secret!;

  // A request that arrives in the open conversation takes the keys, unless Alan is typing somewhere or has
  // words waiting in the message box. Not on a phone: that would open its keyboard unasked.
  useEffect(() => {
    if (!app.wide || app.overlay || app.convId !== message.conversation_id) return;
    if (isTyping(document.activeElement as HTMLElement | null)) return;
    if ((app.store.drafts.get(message.conversation_id) ?? "").trim()) return;
    field.current?.focus();
  }, [s.id]);

  const close = (state: SecretState, why: string | null) => {
    closedHere.set(s.id, { state, why });
    app.redraw();
  };
  const answer = async (skip: boolean) => {
    if (busy) return;
    const el = field.current;
    let value: string | null = null;
    if (!skip) {
      value = el?.value ?? "";
      const problem = valueProblem(value);
      if (problem) {
        setError(problem);
        return;
      }
    }
    if (el) el.value = "";
    setFilled(false);
    setShown(false);
    setBusy(true);
    setError(null);
    try {
      const sent = value;
      value = null;
      const got = (await app.requests.answerSecret(s, sent)).state;
      if (got !== "pending") close(got, null);
    } catch (e) {
      const failed = answerFailure(e);
      if (failed.closed) close(failed.closed, failed.text);
      else setError(failed.text);
    } finally {
      setBusy(false);
    }
  };
  const left = s.expires_at - app.store.serverNow();
  const changed = keyChanged(s);
  const key = useFingerprint(s.seal?.identity ?? null);
  const known = useFingerprint(changed ? trustedKey() : null);

  return (
    <div class="secretcard" data-secret="pending" role="group" aria-label={`Secret requested: ${s.label}`}
      onClick={(e) => e.stopPropagation()}>
      <div class="secrethead">
        <span class="lock"><Lock size={14} /></span>
        <b class="label">{s.label}</b>
        <span class="grow" />
        {of > 1 && <span class="meta count" title="Requests waiting in this conversation; the oldest first">1 of {of}</span>}
        <span class="meta expires" title="When the agent stops waiting">{expiresIn(left)}</span>
      </div>
      {s.reason && <div class="reason">{s.reason}</div>}
      {changed && (
        <div class="secretkey" role="alert">
          <span>Claub's encryption key has changed. That is expected only if its data was moved or restored; otherwise
            someone may be in between, so skip this.</span>
          <span class="keys">was {known} · now {key}</span>
        </div>
      )}
      <div class="secretrow">
        <div class="secretfield">
          <input ref={field} {...(shown ? { type: "text" as const } : { type: "password" as const })} name={`claub-secret-${s.id}`} aria-label={s.label}
            placeholder="Paste or type it" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck={false}
            data-1p-ignore data-lpignore="true" data-bwignore data-form-type="other"
            maxLength={SECRET_MAX} disabled={busy || changed}
            onInput={(e) => {
              setFilled((e.target as HTMLInputElement).value.length > 0);
              if (error) setError(null);
            }}
            onFocus={() => { if (app.pane !== "conv") { app.pane = "conv"; app.redraw(); } }}
            onKeyDown={(e) => {
              if (e.isComposing) return;
              if (e.key === "Enter") {
                e.preventDefault();
                void answer(false);
              } else if (e.key === "Escape" || (e.ctrlKey && e.key === "[")) {
                e.preventDefault();
                e.stopPropagation();
                field.current?.blur();
              }
            }} />
          <button type="button" class="eye" aria-label={shown ? "Hide" : "Show"} title={shown ? "Hide" : "Show"} aria-pressed={shown}
            disabled={busy} onClick={() => { setShown(!shown); field.current?.focus(); }}>
            {shown ? <EyeOff size={15} /> : <Eye size={15} />}
          </button>
        </div>
        {changed
          ? <button type="button" class="pill" onClick={() => { trustKey(s.seal!.identity); app.redraw(); }}>Trust new key</button>
          : <button type="button" class="pill primary" disabled={busy || !filled} onClick={() => void answer(false)}>Save</button>}
        <button type="button" class="pill" disabled={busy} onClick={() => void answer(true)}>Skip</button>
      </div>
      <div class="secretnote">
        {error
          ? <span class="error" role="alert">{error}</span>
          : <span class="meta">{busy ? "Sending…" : <>Encrypted here for Claub{key && <> (key {key})</>}; the agent never sees it.</>}</span>}
      </div>
    </div>
  );
}
