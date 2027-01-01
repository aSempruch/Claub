// The composer's dictation, as the Android app's `DictationBar`: while it listens the message box
// is this bar instead (Cancel, a pulsing dot, "Listening" or "Connecting · your words are kept", a
// scrolling waveform of the mic's loudness, and one Stop and send button, after `attach`: the message
// box's paperclip). It is always one line high and shows no preview of the words heard (Alan,
// 2026-12-16: it grew the box and moved the send button); `data-heard` carries the message so far for
// tests. From Stop and send the box is back and the words wait in the thread ("Transcribing…").
// Enter is Stop and send too (Alan, 2026-12-19), unless a field or a button has the keys.
// Esc is Cancel (Alan, 2027-01-01), unless a field, a dialog over the bar or a key sequence has it.
import type { ComponentChildren } from "preact";
import { useEffect, useRef } from "preact/hooks";
import type { App } from "./app.ts";
import { isTyping, tokenOf } from "../keys/engine.ts";
import { Mic, Send } from "./icons.tsx";

/** Each bar is this wide with this gap, in CSS pixels, whatever the width: a wider bar shows more of the past. */
const BAR_W = 3, BAR_GAP = 3;
/** Levels kept, enough for the widest bar (about 15 s at one level per 50 ms). */
const HISTORY = 300;

/**
 * The mic's level over the last few seconds, newest at the right. It reads the level on each
 * animation frame (about every 50 ms) and draws on a canvas itself, so nothing else redraws.
 * The bars keep one size on any screen; how many fit sets how far back the waveform reaches.
 */
function Waveform(props: { app: App }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const levels: number[] = new Array(HISTORY).fill(0);
    let raf = 0, last = 0;
    const draw = (t: number) => {
      raf = requestAnimationFrame(draw);
      if (t - last < 50) return;
      last = t;
      const c = canvas.current;
      const ctx = c?.getContext("2d");
      if (!c || !ctx) return;
      levels.shift();
      levels.push(props.app.dictations.level);
      const dpr = window.devicePixelRatio || 1;
      const w = c.clientWidth, h = c.clientHeight;
      if (c.width !== Math.round(w * dpr)) c.width = Math.round(w * dpr);
      if (c.height !== Math.round(h * dpr)) c.height = Math.round(h * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = getComputedStyle(c).color;
      const pitch = BAR_W + BAR_GAP;
      const n = Math.min(HISTORY, Math.max(1, Math.floor((w + BAR_GAP) / pitch)));
      const x0 = w - (n * pitch - BAR_GAP);
      for (let i = 0; i < n; i++) {
        const v = levels[HISTORY - n + i];
        const bh = Math.max(BAR_W, v * h);
        const x = x0 + i * pitch, y = (h - bh) / 2;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x, y, BAR_W, bh, BAR_W / 2);
        else ctx.rect(x, y, BAR_W, bh);
        ctx.fill();
      }
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [props.app]);
  return <canvas class="dictwave" ref={canvas} aria-hidden="true" />;
}

/** The bar that stands for the message box `box` while its dictation listens; null when none does. */
export function DictationBar(props: { app: App; box: string; attach?: ComponentChildren }) {
  const { app, box } = props;
  const d = app.dictations.of(box);
  const listening = d?.state.phase === "listening";
  // Enter stops and sends, as the button does: caught before the keys engine (where Enter opens the row).
  // A field keeps it (a message typed meanwhile is sent by it) and so does a focused button (Cancel cancels).
  useEffect(() => {
    if (!listening) return;
    const enter = (e: KeyboardEvent) => {
      if (e.key !== "Enter" || e.shiftKey || e.ctrlKey || e.altKey || e.metaKey || e.isComposing || e.repeat) return;
      const target = e.target as HTMLElement | null;
      if (isTyping(target) || target?.closest?.("button, a")) return;
      if (app.dictations.starting) return;
      e.preventDefault();
      e.stopPropagation();
      app.stopDictation();
    };
    window.addEventListener("keydown", enter, true);
    return () => window.removeEventListener("keydown", enter, true);
  }, [app, listening]);
  // Esc cancels, as the × does (a focused button too); also while the microphone starts.
  useEffect(() => {
    if (!listening) return;
    const esc = (e: KeyboardEvent) => {
      if (tokenOf(e) !== "<esc>" || isTyping(e.target as HTMLElement | null)) return;
      const over = app.overlay && !(app.overlay.kind === "prompt" && app.overlay.dictate === box);
      if (over || app.flash || app.keys.busy) return; // Esc closes that first
      e.preventDefault();
      e.stopPropagation();
      app.dictations.cancel();
    };
    window.addEventListener("keydown", esc, true);
    return () => window.removeEventListener("keydown", esc, true);
  }, [app, box, listening]);
  if (!d || d.state.phase !== "listening") return null;
  const starting = app.dictations.starting;
  return (
    <div class="dictation" data-testid="dictation" data-heard={d.state.text}>
      <button class="dictcancel" aria-label="Cancel dictation" title="Cancel dictation (Esc)" onClick={() => app.dictations.cancel()}>×</button>
      <div class="dictbody">
        <div class="dictstatus">
          <span class="dictlabel">
            <span class="dictdot" />
            <span class="dicttext" data-testid="dictation-status">{starting ? "Starting the microphone…" : d.state.connected ? "Listening" : "Connecting · your words are kept"}</span>
          </span>
          <Waveform app={app} />
        </div>
      </div>
      {props.attach}
      <button class="sendbtn" aria-label="Stop and send" title="Stop and send (Enter)" disabled={starting} onClick={() => app.stopDictation()}>
        <Send size={16} />
      </button>
    </div>
  );
}

/**
 * The mic: in send's place while the box has nothing to send, beside it otherwise (what was typed is
 * the start of the dictated message, and the files go with it). Hidden when the server cannot hear dictation.
 */
export function MicButton(props: { app: App; box: string }) {
  const { app, box } = props;
  if (!app.can("dictate")) return null;
  // Another dictation listening is stopped and sent first; this one queues behind it.
  const listening = !!app.dictations.active;
  const typed = !!app.store.drafts.get(box)?.trim();
  return (
    <button class="sendbtn micbtn" aria-label="Dictate" disabled={app.dictations.starting}
      title={listening ? "Send the dictation running and dictate here" : typed ? "Dictate the rest of the message" : app.attaching.of(box).length ? "Dictate a message to send with the files" : "Dictate a message"}
      onClick={() => app.dictate(box)}>
      <Mic size={17} />
    </button>
  );
}

/**
 * Dictated words after Stop and send, in the thread until Claub has all of them (and the dictations
 * before them are sent); `typed`: a message typed meanwhile, which goes after them. `step`: into a
 * running turn, so held at its end with the other messages the agent has not read (`LiveTurn`).
 */
export function DictatingRow(props: { text: string; typed?: boolean; step?: boolean }) {
  return (
    <div class={(props.step ? "step-steer" : "row msg user") + " pending dictating"} data-testid={props.typed ? "held" : "dictating"}>
      <div class="bubblewrap">
        {props.text.trim() && <div class="bubble">{props.text}</div>}
        <div class="sendstate"><span class="spinner" aria-hidden="true" />{props.typed ? "After the dictation…" : "Transcribing…"}</div>
      </div>
    </div>
  );
}
