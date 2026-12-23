// The call in this tab, as a bar across the top of the panes: ringing (Answer, Decline), then the
// topic and conversation, "Connecting…" or the timer (the phone icon glows while the agent speaks),
// the microphone in use (the system default, followed) with the level of what is sent, Mute and
// Hang up. An ended call stays a moment with why it ended.
import { useEffect, useRef } from "preact/hooks";
import { endedText, type CallManager } from "../call/manager.ts";
import { meter } from "../call/pcm.ts";
import { elapsedClock } from "../model/fmt.ts";
import { useApp, useTick } from "./hooks.ts";
import { HangUp, Mic, MicOff, Phone } from "./icons.tsx";
import { PathText } from "./parts.tsx";

const BARS = [0.2, 0.4, 0.6, 0.8];

/**
 * The level of the frames going up, as four bars (a dot under reduced motion). It reads the
 * session at about 16 fps and sets transforms itself, so nothing redraws; it is flat when muted
 * or when nothing is being sent.
 */
function MicMeter(props: { calls: CallManager }) {
  const el = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    const t = setInterval(() => {
      const root = el.current;
      if (!root) return;
      const m = meter(props.calls.session?.micLevel ?? 0);
      root.dataset.on = m > BARS[0] ? "1" : "";
      root.querySelectorAll<HTMLElement>("i").forEach((bar, i) => {
        bar.style.transform = `scaleY(${Math.max(0.15, Math.min(1, (m - BARS[i] + 0.2) / 0.2))})`;
      });
    }, 60);
    return () => clearInterval(t);
  }, [props.calls]);
  return <span class="micmeter" ref={el} data-meter aria-hidden="true">{BARS.map(() => <i />)}</span>;
}

export function CallBar() {
  const app = useApp();
  const calls = app.calls;
  const v = calls.view;
  useTick(250, !!v && v.phase !== "ended");
  if (!v) return null;
  const conv = app.conversation(v.conversationId);
  const path = conv?.topic_path.length ? conv.topic_path : app.pathOf(v.topicId);
  const open = () => app.openConversation(v.conversationId);
  const where = (
    <button class="callwhere" title="Open the call's conversation (Space v o)" onClick={open}>
      {path.length ? <PathText path={path} /> : <span class="title">{v.title}</span>}
      {conv && <span class="convtitle">{conv.title}</span>}
    </button>
  );

  if (v.phase === "ringing") {
    return (
      <div class="callbar ringing" role="alertdialog" aria-label="Incoming call" data-call="ringing">
        <span class="callicon ring"><Phone size={15} /></span>
        <span class="callstate">Incoming call</span>
        {where}
        <span class="grow" />
        <button class="pill small decline" onClick={() => app.calls.decline()} title="Decline (Space v d)">Decline</button>
        <button class="pill small primary answer" onClick={() => app.answerCall()} title="Answer (Space v v)"><Phone size={13} /> Answer</button>
      </div>
    );
  }

  if (v.phase === "ended") {
    return (
      <div class="callbar ended" role="status" data-call="ended">
        <span class="callicon"><HangUp size={15} /></span>
        <span class="callstate">{endedText(v.reason)}</span>
        {where}
      </div>
    );
  }

  const connected = v.phase === "connected" && v.connectedAt !== null;
  const state = v.phase === "reconnecting" ? "Reconnecting…" : !connected ? "Connecting…" : elapsedClock((Date.now() - v.connectedAt!) / 1000);
  const speaking = connected && !v.muted && calls.speaking;
  const echo = calls.session?.audio.echoCancelled === false;
  const mic = calls.session?.audio.micName;
  return (
    <div class={"callbar live" + (v.muted ? " muted" : "")} role="region" aria-label="Call" data-call={v.phase}>
      <span class={"callicon" + (speaking ? " speaking" : "")} data-speaking={speaking ? "" : undefined}><Phone size={15} /></span>
      <span class="callstate timer" data-timer>{state}</span>
      {where}
      {mic && <span class="meta callmic" data-mic title="The system's default input">Mic: {mic}</span>}
      {mic && <MicMeter calls={calls} />}
      {echo && <span class="meta" title="The browser says it is not cancelling echo">use headphones</span>}
      <span class="grow" />
      <button class={"pill small mute" + (v.muted ? " on" : "")} aria-label={v.muted ? "Unmute" : "Mute"} aria-pressed={v.muted} onClick={() => app.calls.toggleMute()} title="Mute (Space v m)">
        {v.muted ? <MicOff size={13} /> : <Mic size={13} />} <span class="mutelabel">{v.muted ? "Unmute" : "Mute"}</span>
      </button>
      <button class="pill small hangup" onClick={() => app.calls.hangup()} title="Hang up (Space v h)"><HangUp size={13} /> Hang up</button>
    </div>
  );
}
