// The frame: Home (the one sidebar) and the conversation (or a topic's details) side by side on a wide
// window, one at a time on a narrow one; the key
// listener; the status line; whatever is drawn over the panes.
import { useEffect, useLayoutEffect, useRef } from "preact/hooks";
import { Ringer } from "../call/ringer.ts";
import { isTyping, tokenOf } from "../keys/engine.ts";
import { ModifierTap } from "../keys/modtap.ts";
import { showKey } from "../keys/keymap.ts";
import { deviceId } from "../push.ts";
import { presenceTracker } from "../model/presence.ts";
import { CallBar } from "./CallBar.tsx";
import { labelBoxes, paintFlash } from "./flash.ts";
import { ConversationPane } from "./Conversation.tsx";
import type { App } from "./app.ts";
import { useApp } from "./hooks.ts";
import { Home, UsageMeter, topicMenu } from "./Home.tsx";
import { Agents, Keyboard } from "./icons.tsx";
import { modeBadge, type Mode } from "../model/tree.ts";
import { Overlays } from "./Overlays.tsx";
import { Picker } from "./Picker.tsx";
import { TopicPane } from "./TopicPane.tsx";
import { WhichKey } from "./WhichKey.tsx";
import { MachineIcon, MarkGlyph, machineAccent } from "./parts.tsx";

const WIDE = "(min-width: 980px)";

const STATE: Record<string, string> = {
  starting: "starting", connecting: "connecting…", online: "online", offline: "offline · showing what is stored here",
  signed_out: "signed out", too_old: "update needed",
};

/** The `s` jump drawn over the panes: the backdrop and matches as highlights, the labels after them. */
function FlashLayer() {
  const app = useApp();
  const flash = app.flash;
  useLayoutEffect(() => {
    paintFlash(flash ? document.querySelector(".shell") : null, flash?.hits ?? null, flash?.screen ?? null);
  });
  useEffect(() => () => paintFlash(null, null, null), []);
  const open = flash !== null;
  useEffect(() => {
    if (!open) return;
    const again = () => app.flashRefresh();
    window.addEventListener("scroll", again, true);
    window.addEventListener("resize", again);
    return () => {
      window.removeEventListener("scroll", again, true);
      window.removeEventListener("resize", again);
    };
  }, [app, open]);
  if (!flash) return null;
  return (
    <div class="flash-layer" aria-hidden="true">
      {labelBoxes(flash.hits, flash.screen).map((b) => (
        <span key={b.label} class="flash" style={{ left: `${b.left}px`, top: `${b.top}px`, height: `${b.height}px`, lineHeight: `${b.height}px` }}>{b.label}</span>
      ))}
    </div>
  );
}

/** The tab being dragged; a drop on another tab puts it there (its left half before that tab, its right half after). */
let draggingTab: Mode | null = null;

/** Drag a tab onto another to reorder them, on every client (`Settings.tab_order`, 2.45; Alan, 2026-12-21). */
function tabDrag(app: App, mode: Mode) {
  const clear = (el: HTMLElement) => el.classList.remove("drop-before", "drop-after");
  const right = (e: DragEvent) => {
    const box = (e.currentTarget as HTMLElement).getBoundingClientRect();
    return e.clientX > box.left + box.width / 2;
  };
  const target = (e: DragEvent): Mode[] | null => {
    if (!draggingTab || draggingTab === mode) return null;
    const order = app.tree.modes().filter((m) => m !== draggingTab);
    order.splice(order.indexOf(mode) + (right(e) ? 1 : 0), 0, draggingTab);
    return order.join("\n") === app.tree.modes().join("\n") ? null : order;
  };
  return {
    draggable: app.wide,
    onDragStart: (e: DragEvent) => {
      draggingTab = mode;
      e.dataTransfer?.setData("text/plain", mode);
      if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
    },
    onDragEnd: () => { draggingTab = null; },
    onDragOver: (e: DragEvent) => {
      const el = e.currentTarget as HTMLElement;
      if (!target(e)) return clear(el);
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      el.classList.toggle("drop-after", right(e));
      el.classList.toggle("drop-before", !right(e));
    },
    onDragLeave: (e: DragEvent) => clear(e.currentTarget as HTMLElement),
    onDrop: (e: DragEvent) => {
      clear(e.currentTarget as HTMLElement);
      const order = target(e);
      draggingTab = null;
      if (!order) return;
      e.preventDefault();
      app.setTabOrder(order);
    },
  };
}

/** The top tabs (2.8): the regular agents, and system mode. Only there while the instance has a system topic.
 * The subscription usage meter lives in the strip, so it takes no room in Home's header, at its right end
 * (Alan, 2026-12-15; on a phone too since 2026-12-17). */
function ModeTabs() {
  const app = useApp();
  if (!app.tree.hasSystem()) return null;
  const open = app.mode();
  const tab = (mode: Mode, label: string, icon: preact.JSX.Element) => {
    const badge = modeBadge(app.tree, mode); // the open tab keeps it too: its width doesn't jump (Alan, 2026-12-21)
    const system = app.tree.systemTopic(mode);
    return (
      <button role="tab" key={mode} data-mode={mode} class={"modetab " + (system ? "system" : "agents") + (mode === open ? " open" : "")} aria-selected={mode === open}
        {...tabDrag(app, mode)}
        style={system ? machineAccent(app.tree.color(system)) : undefined}
        title={`${label} (Shift-H / Shift-L move between tabs; Space m switches)`} onClick={() => app.setMode(mode)}
        onContextMenu={system ? (e) => { e.preventDefault(); topicMenu(app, e, system.id); } : undefined}>
        {icon}<span>{label}</span>
        {badge.running && <MarkGlyph mark="running" />}
        {badge.needs > 0 && <span class="count">{badge.needs}</span>}
        {badge.needs === 0 && badge.unread && <span class="dot" aria-label="unread" />}
      </button>
    );
  };
  return (
    <nav class="modetabs">
      <div class="modetablist" role="tablist" aria-label="Mode">
        {app.tree.modes().map((mode) => {
          const t = app.tree.systemTopic(mode);
          return t ? tab(mode, t.title, <MachineIcon topic={t} size={15} />) : tab(mode, "Agents", <Agents size={15} />);
        })}
      </div>
      <UsageMeter app={app} />
    </nav>
  );
}

export function Shell() {
  const app = useApp();

  useLayoutEffect(() => {
    const media = window.matchMedia(WIDE);
    const set = () => {
      app.wide = media.matches;
      app.redraw();
    };
    set();
    media.addEventListener("change", set);
    return () => media.removeEventListener("change", set);
  }, [app]);

  // On a narrow window a pane over Home (a conversation, a topic's details) is a history entry of its own, so
  // the back gesture and the browser's Back return to Home as the Back button does. The Back button and a
  // return to Home by other means take the entry off again (`popping` until its popstate has come).
  const over = !app.wide && app.pane !== "home";
  // Only a pane that was over Home here is taken off: after a reload the entry is marked before the app has
  // put its pane back.
  const popping = useRef(false);
  const wasOver = useRef(false);
  useEffect(() => {
    const marked = (history.state as { claubPane?: boolean } | null)?.claubPane === true;
    if (over && !marked && !popping.current) history.pushState({ claubPane: true }, "", location.href);
    else if (!over && wasOver.current && marked && !popping.current) {
      popping.current = true;
      history.back();
    }
    wasOver.current = over;
  }, [app, over, app.pane]);
  useEffect(() => {
    const pop = () => {
      popping.current = false;
      if (app.wide) return;
      if (app.overlay) app.closeOverlay();
      if (app.pane !== "home") app.goBack();
      if (app.pane === "home") history.replaceState(null, "", "#/");
      app.redraw();
    };
    window.addEventListener("popstate", pop);
    return () => window.removeEventListener("popstate", pop);
  }, [app]);

  // A phone's on-screen keyboard: iOS shrinks only the visual viewport and scrolls the page under it, so on a
  // narrow window the frame is sized and placed to the visual viewport (`--app-h`, `--app-top` in styles.css),
  // which keeps the message box just above the keyboard.
  useEffect(() => {
    const vv = window.visualViewport;
    if (app.wide || !vv) return;
    const root = document.documentElement.style;
    const fit = () => {
      root.setProperty("--app-h", `${vv.height}px`);
      root.setProperty("--app-top", `${vv.offsetTop}px`);
      // the keyboard is up (it covers the home indicator, so the bottom safe area is not needed)
      if (document.documentElement.clientHeight - vv.height > 120) root.setProperty("--safe-bottom", "0px");
      else root.removeProperty("--safe-bottom");
    };
    fit();
    vv.addEventListener("resize", fit);
    vv.addEventListener("scroll", fit);
    return () => {
      vv.removeEventListener("resize", fit);
      vv.removeEventListener("scroll", fit);
      root.removeProperty("--app-h");
      root.removeProperty("--app-top");
      root.removeProperty("--safe-bottom");
    };
  }, [app, app.wide]);

  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      const token = tokenOf(e);
      if (!token) return;
      const target = e.target as HTMLElement | null;
      if (isTyping(target)) return; // a field has the keys; it handles its own Esc and Enter
      if (app.overlay) {
        if (token === "<esc>") {
          e.preventDefault();
          app.closeOverlay();
        }
        return;
      }
      if (app.flash) {
        e.preventDefault();
        app.flashKey(token);
        return;
      }
      const tag = target?.tagName;
      if ((tag === "BUTTON" || tag === "A") && token === "<cr>" && !app.keys.busy) return; // Enter presses a focused button; Space stays the leader
      if (token === "<bs>") {
        if (app.keys.back()) e.preventDefault();
        return;
      }
      if (token === "<tab>") return;
      if (e.repeat && app.holding(e.code)) return e.preventDefault(); // a held j or k scrolls on its own until it is let go
      app.pressCode = e.code;
      try {
        if (app.keys.press(token)) e.preventDefault();
      } finally {
        app.pressCode = null;
      }
    };
    const up = (e: KeyboardEvent) => app.endHold(e.code);
    const lost = () => app.endHold();
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    window.addEventListener("blur", lost);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      window.removeEventListener("blur", lost);
    };
  }, [app]);

  // Option (left or right) tapped on its own toggles dictation, wherever the keys are, a field included: it starts one
  // where Enter would (the open conversation, after what is typed in its box) or stops and sends the one listening
  // (Alan, 2026-12-21). Enter keeps working as before. In capture, so no field or the keys engine sees it first.
  useEffect(() => {
    const tap = new ModifierTap("Alt");
    const down = (e: KeyboardEvent) => tap.keydown(e, performance.now());
    const up = (e: KeyboardEvent) => {
      if (!tap.keyup(e, performance.now()) || e.isComposing) return;
      e.preventDefault(); // Firefox on Windows/Linux would move to the menu bar
      if (app.dictations.starting) return;
      if (app.dictations.active?.state.phase === "listening") return app.stopDictation();
      if (app.overlay) return; // a dialog or a picker is open: nothing to dictate into
      app.dictateHere();
    };
    const cancel = () => tap.cancel();
    window.addEventListener("keydown", down, true);
    window.addEventListener("keyup", up, true);
    window.addEventListener("pointerdown", cancel, true);
    window.addEventListener("blur", cancel);
    return () => {
      window.removeEventListener("keydown", down, true);
      window.removeEventListener("keyup", up, true);
      window.removeEventListener("pointerdown", cancel, true);
      window.removeEventListener("blur", cancel);
    };
  }, [app]);

  // Put the cursor row (in the conversation: the message asked for) where the last action asked, once the rows are drawn.
  useLayoutEffect(() => {
    if (app.scrollHome) {
      // Home follows the open conversation while another pane has the keys (App.followInHome).
      const block = app.scrollHome;
      app.scrollHome = null;
      const key = app.cursorOf("home");
      if (key) app.rowEl("home", key)?.scrollIntoView({ block });
    }
    const want = app.scroll;
    if (!want) return;
    app.scroll = null;
    const key = want.key ?? app.cursorOf(want.pane);
    if (!key) return; // the conversation without a message asked for keeps itself where it is
    app.rowEl(want.pane, key)?.scrollIntoView({ block: want.block });
  });

  // Presence: what this device shows and whether Alan is using it (when frames go: model/presence.ts).
  const shown = (app.wide || app.pane === "conv") && app.convId && !app.convId.includes(":") ? app.convId : null;
  useEffect(() => {
    const { send, touch } = presenceTracker(shown, {
      now: () => Date.now(),
      visible: () => document.visibilityState === "visible",
      focused: () => document.hasFocus(),
      send: (frame) => app.sync.setPresence({ device_id: deviceId(), ...frame }),
    });
    send();
    const timer = setInterval(send, 60000);
    window.addEventListener("keydown", touch);
    window.addEventListener("pointerdown", touch);
    window.addEventListener("focus", touch);
    window.addEventListener("blur", send);
    document.addEventListener("visibilitychange", send);
    return () => {
      clearInterval(timer);
      window.removeEventListener("keydown", touch);
      window.removeEventListener("pointerdown", touch);
      window.removeEventListener("focus", touch);
      window.removeEventListener("blur", send);
      document.removeEventListener("visibilitychange", send);
    };
  }, [app, shown]);

  // A call ringing in this tab rings out loud (when the browser allows it) and in the title.
  const ringer = useRef<Ringer | null>(null);
  const ringing = app.calls.view?.phase === "ringing" ? app.calls.view : null;
  useEffect(() => {
    if (!ringing) return;
    const r = (ringer.current ??= new Ringer());
    r.start(ringing.title);
    return () => r.stop();
  }, [ringing?.callId]);

  const conn = app.store.conn;
  // Waiting: still tried until the server answers. Refused (4xx): kept until retried or discarded.
  const waiting = app.store.outbox.filter((o) => o.state === "pending").length;
  const refused = app.store.outbox.length - waiting;
  const typing = typeof document !== "undefined" && isTyping(document.activeElement as HTMLElement | null);
  const pending = [app.keyState.count !== null ? String(app.keyState.count) : "", ...app.keyState.pending.map(showKey)].filter(Boolean).join(" ");
  return (
    <div class={"shell " + (app.wide ? "wide" : "narrow") + ` at-${app.pane}` + (app.flash ? " flashing" : "") + (app.mode() !== "agents" ? " system" : "")}
      style={machineAccent(app.tree.color(app.tree.systemTopic(app.mode())))}>
      {/* On a phone the status line is easy to miss: signed out (Access's session ended) is a bar along the top.
          Only a page load lets Access sign in again, so it reloads. */}
      {!app.wide && conn === "signed_out" && (
        <button class="signedout" data-signed-out onClick={() => location.reload()}>Signed out. Tap to sign in again.</button>
      )}
      <CallBar />
      <ModeTabs />
      <main class="panes">
        {(app.wide || app.pane === "home") && <Home />}
        {(app.wide ? app.right === "topic" : app.pane === "topic") && <TopicPane />}
        {(app.wide ? app.right === "conv" : app.pane === "conv") && <ConversationPane />}
      </main>
      <div class={"status " + conn} role="status">
        <span class={"mode" + (typing ? " insert" : "")}>{app.flash ? "JUMP" : typing ? "INSERT" : "NORMAL"}</span>
        {app.flash && <kbd class="pending flashprompt" title="The jump's search: type more, its label, Enter, Backspace or Esc">{app.flash.pattern}<i /></kbd>}
        <span class={"conn " + conn}><i />{STATE[conn]}</span>
        {conn === "signed_out" && <button class="link" onClick={() => location.reload()}>Sign in again</button>}
        {conn === "too_old" && <button class="link" onClick={() => location.reload()}>Reload</button>}
        {conn === "offline" && <button class="link" onClick={() => app.sync.reconnect()}>Try now</button>}
        {waiting > 0 && <span class="meta">{waiting} to send</span>}
        {refused > 0 && <button class="link danger" onClick={() => { app.overlay = { kind: "not-sent" }; app.redraw(); }}>{refused} not sent</button>}
        <span class="grow" />
        {pending && <kbd class="pending">{pending}</kbd>}
        <button class="link keys" onClick={() => app.pick("help")} title="Every key (Space f h)"><Keyboard size={14} /> keys</button>
      </div>
      <FlashLayer />
      <WhichKey />
      {app.overlay?.kind === "picker" && <Picker key={app.overlay.mode + (app.overlay.subject ?? "")} mode={app.overlay.mode} subject={app.overlay.subject} />}
      <Overlays app={app} />
      {app.toast && <div class="toast" role="status">{app.toast.text}</div>}
    </div>
  );
}
