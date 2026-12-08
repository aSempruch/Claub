// The composer's dictation, as the Android app's `DictationBar`: while it listens the message box
// is this bar instead (Cancel, a pulsing dot, "Listening" or "Connecting · your words are kept", a
// scrolling waveform of the mic's loudness, the words Claub has heard so far, and one Stop and send
// button). From Stop and send the box is back and the words wait in the thread ("Transcribing…").
import { useEffect, useRef } from "preact/hooks";
import type { App } from "./app.ts";
import { Mic, Send } from "./icons.tsx";

/** The words shown are the newest this many characters. */
const MAX_SHOWN = 400;
const BARS = 40;

/**
 * The mic's level over the last couple of seconds, newest at the right. It reads the level on each
 * animation frame (about every 50 ms) and draws on a canvas itself, so nothing else redraws.
 */
function Waveform(props: { app: App }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const levels: number[] = new Array(BARS).fill(0);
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
      const step = w / BARS, bw = Math.max(1.5, step * 0.55);
      levels.forEach((v, i) => {
        const bh = Math.max(2, v * h);
        ctx.fillRect(i * step + (step - bw) / 2, (h - bh) / 2, bw, bh);
      });
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [props.app]);
  return <canvas class="dictwave" ref={canvas} aria-hidden="true" />;
}

/** The bar that stands for the message box `box` while its dictation listens; null when none does. */
export function DictationBar(props: { app: App; box: string }) {
  const { app, box } = props;
  const d = app.dictations.of(box);
  if (!d || d.state.phase !== "listening") return null;
  const starting = app.dictations.starting;
  const text = d.state.text;
  return (
    <div class="dictation" data-testid="dictation">
      <button class="dictcancel" aria-label="Cancel dictation" title="Cancel dictation" onClick={() => app.dictations.cancel()}>×</button>
      <div class="dictbody">
        <div class="dictstatus">
          <span class="dictdot" />
          <span data-testid="dictation-status">{starting ? "Starting the microphone…" : d.state.connected ? "Listening" : "Connecting · your words are kept"}</span>
          <Waveform app={app} />
        </div>
        {text.trim() && <div class="dicttext" data-testid="dictation-text">{text.length > MAX_SHOWN ? "…" + text.slice(-MAX_SHOWN) : text}</div>}
      </div>
      <button class="sendbtn" aria-label="Stop and send" title="Stop and send" disabled={starting} onClick={() => app.stopDictation()}>
        <Send size={16} />
      </button>
    </div>
  );
}

/** The mic, in send's place while the box has nothing to send. Hidden when the server cannot hear dictation. */
export function MicButton(props: { app: App; box: string }) {
  const { app, box } = props;
  if (!app.can("dictate")) return null;
  const busy = !!app.dictations.active;
  const uploading = !app.attaching.settled(box);
  return (
    <button class="sendbtn micbtn" aria-label="Dictate" disabled={busy || uploading}
      title={busy ? "A dictation is running" : uploading ? "Files are still uploading" : app.attaching.of(box).length ? "Dictate a message to send with the files" : "Dictate a message"}
      onClick={() => app.dictate(box)}>
      <Mic size={17} />
    </button>
  );
}

/** Dictated words after Stop and send, in the thread until Claub has all of them. */
export function DictatingRow(props: { text: string }) {
  return (
    <div class="row msg user pending dictating" data-testid="dictating">
      <div class="bubblewrap">
        {props.text.trim() && <div class="bubble">{props.text}</div>}
        <div class="sendstate"><span class="spinner" aria-hidden="true" />Transcribing…</div>
      </div>
    </div>
  );
}
