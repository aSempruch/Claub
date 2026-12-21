// Conversation composer: auto-sizing text input, file picker/paste/chips, send/stop and dictation bar.
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { pastesFiles, sizeText } from "../model/attaching.ts";
import type { App } from "./app.ts";
import { DictationBar, MicButton } from "./Dictation.tsx";
import { Camera, Paperclip, Send } from "./icons.tsx";

/** Files dragged over a conversation with a message box (not a closed one). */
export function canDrop(app: App, id: string, e: DragEvent): boolean {
  if (!e.dataTransfer?.types.includes("Files")) return false;
  return !app.conversation(id)?.closed;
}

export function MessageBox(props: { app: App; convId: string }) {
  const { app, convId } = props;
  const conv = app.conversation(convId);
  const [text, setText] = useState(app.store.drafts.get(convId) ?? "");
  const box = useRef<HTMLTextAreaElement>(null);
  // The app changes the saved draft itself when a dictation takes the box's text or gives it back.
  useEffect(() => setText(app.store.drafts.get(convId) ?? ""), [convId, app.draftsChanged]);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 220) + "px";
  }, [text, convId]);
  useLayoutEffect(() => {
    if (!app.wantBox || !box.current) return;
    app.wantBox = false;
    box.current.focus();
  });
  const running = !!conv && conv.run !== "idle";
  const beam = !conv || conv.run === "idle" ? "idle" : conv.run === "queued" ? "queued" : app.store.liveTurn(convId)?.text ? "writing" : "working";
  const files = useRef<HTMLInputElement>(null);
  const camera = useRef<HTMLInputElement>(null);
  const picked = app.attaching.of(convId);
  const sendable = app.canSend(convId, text);
  const send = () => {
    if (!sendable) return;
    app.sendFromBox(text);
    setText("");
  };
  if (conv?.closed) {
    return (
      <div class="composer closed">
        <span>Its topic is closed.</span>
        <button class="pill" onClick={() => app.act("topic-close", null, { topicId: conv.topic_id })}>Reopen the topic</button>
      </div>
    );
  }
  // Files a dictation sends (picked before its Stop and send) still show, but are not this box's to send.
  const own = picked.filter((p) => p.owner === undefined).length;
  const stop = running && !text.trim() && own === 0;
  // A message sent during the turn waits for it (2.37): Send stays, as Send now, which interrupts the turn so it is
  // answered at once (Alan, 2026-12-16). Stop stays beside it.
  const sendNow = stop && conv?.run === "running" && (conv.waiting ?? 0) > 0;
  const listening = app.dictations.of(convId)?.state.phase === "listening";
  const chips = picked.length > 0 && (
    <div class="picked" aria-label="Files to send">
      {picked.map((p) => (
        <span key={p.key} class={"pickedfile " + p.state} title={p.error ?? `${p.name} · ${sizeText(p.size)}`}>
          <Paperclip size={11} /><span class="t">{p.name}</span>
          <span class="meta">{p.state === "uploading" ? "uploading…" : p.state === "failed" ? `not uploaded: ${p.error}` : sizeText(p.size)}</span>
          <button class="x" aria-label={`Remove ${p.name}`} title="Remove" onClick={() => app.attaching.remove(convId, p.key)}>×</button>
        </span>
      ))}
    </div>
  );
  const picks = (e: Event) => {
    const el = e.target as HTMLInputElement;
    if (el.files?.length) app.attaching.add(convId, el.files);
    el.value = "";
    box.current?.focus();
  };
  // Files picked while a dictation listens go with its words (2026-12-10).
  const attach = (
    <>
      <input ref={files} type="file" multiple hidden data-testid="attach-input" onChange={picks} />
      <button class="attachbtn" aria-label="Attach files" title="Attach files (or paste, or drop them here)" onClick={() => files.current?.click()}>
        <Paperclip size={16} />
      </button>
      {/* On a touch screen, an image input with `capture` opens the camera itself (Alan, 2026-12-19). */}
      {touchScreen() && (
        <>
          <input ref={camera} type="file" accept="image/*" capture="environment" hidden data-testid="camera-input" onChange={picks} />
          <button class="attachbtn" aria-label="Take a photo" title="Take a photo" onClick={() => camera.current?.click()}>
            <Camera size={17} />
          </button>
        </>
      )}
    </>
  );
  if (listening) {
    return (
      <div class="composerwrap">
        {chips}
        <DictationBar app={app} box={convId} attach={attach} />
        <PasteFiles app={app} box={convId} />
      </div>
    );
  }
  // The mic takes send's place while there is nothing to send (beside Stop while a turn runs), and stands
  // beside send otherwise: the dictated words go after the typed text, with the files (2026-12-10).
  const mic = app.can("dictate");
  return (
    <div class="composerwrap">
    {chips}
    <div class={"composer" + (beam !== "idle" ? " beam-" + beam : "")} data-beam={beam}>
      {attach}
      <textarea
        id="message-box" ref={box} rows={1} value={text} placeholder="Message" aria-label="Message"
        onInput={(e) => {
          const v = (e.target as HTMLTextAreaElement).value;
          setText(v);
          app.store.setDraft(convId, v);
        }}
        onFocus={() => { if (app.pane !== "conv") { app.pane = "conv"; app.redraw(); } else app.redraw(); }}
        onBlur={() => app.redraw()}
        onPaste={(e) => {
          const data = e.clipboardData;
          const list = data?.files;
          if (!list?.length || !pastesFiles(data!.getData("text/plain"), [...list].map((f) => f.name))) return;
          e.preventDefault();
          app.attaching.add(convId, list);
        }}
        onKeyDown={(e) => {
          if (e.isComposing) return;
          // On a touch screen without a keyboard's Shift, Return is a new line and the send button sends.
          // Space in a box with no text dictates, files picked or not: they go with the words (Alan, 2026-12-21; it
          // replaced Enter in an empty box, which now only sends). A message never starts with a space.
          if (e.key === " " && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey && mic && !text.trim() && !touchTyping(app)) {
            e.preventDefault();
            if (!app.dictations.starting) app.dictate(convId);
          } else if (e.key === "Enter" && !e.shiftKey && !touchTyping(app)) {
            e.preventDefault();
            send();
          } else if (e.key === "Escape" || (e.ctrlKey && (e.key === "[" || e.key === "k"))) {
            e.preventDefault();
            e.stopPropagation();
            box.current?.blur();
          } else if (e.ctrlKey && e.key === "c" && box.current?.selectionStart === box.current?.selectionEnd) {
            e.preventDefault();
            app.act("stop");
          }
        }}
      />
      {sendNow && (
        <button class="sendbtn stop" aria-label="Stop" title="Stop (Ctrl-c)" onClick={() => app.act("stop")}>
          <span class="square" />
        </button>
      )}
      {sendNow ? (
        <button class="sendbtn now" aria-label="Send now" title="Send now: interrupt the turn so your message is answered at once"
          onClick={() => app.act("send-now")}>
          <Send size={16} />
        </button>
      ) : (stop || !mic || !!text.trim() || own > 0) && (
        <button class={"sendbtn" + (stop ? " stop" : "")} aria-label={stop ? "Stop" : "Send"} title={stop ? "Stop (Ctrl-c)" : "Send (Enter)"}
          disabled={!stop && !sendable} onClick={() => (stop ? app.act("stop") : send())}>
          {stop ? <span class="square" /> : <Send size={16} />}
        </button>
      )}
      {mic && <MicButton app={app} box={convId} />}
    </div>
    </div>
  );
}

/** While a dictation listens there is no message box to paste into: a paste of files anywhere attaches them to it. */
function PasteFiles(props: { app: App; box: string }) {
  const { app, box } = props;
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      const data = e.clipboardData;
      const list = data?.files;
      if (!list?.length || !pastesFiles(data!.getData("text/plain"), [...list].map((f) => f.name))) return;
      e.preventDefault();
      app.attaching.add(box, list);
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
  }, [app, box]);
  return null;
}

/** A narrow window on a touch screen (a phone): typing there is on the on-screen keyboard. */
function touchTyping(app: App): boolean {
  return !app.wide && touchScreen();
}

/** A touch screen (a phone, a tablet): it has a camera the browser opens for a picked photo. */
function touchScreen(): boolean {
  return typeof matchMedia === "function" && matchMedia("(pointer: coarse)").matches;
}
