// App Settings dialog: connection, appearance, Web Push notifications, models, efforts and devices.
import { useEffect, useRef, useState } from "preact/hooks";
import type { Device, ModelOption } from "@protocol";
import { ApiError, NetworkError } from "../data/api.ts";
import { deviceId, disablePush, enablePush, pushState } from "../push.ts";
import { fingerprint, trustedKey } from "../model/sealing.ts";
import { useApp } from "./hooks.ts";
import { EffortChoices, ModelLabel } from "./ModelChoices.tsx";
import { movedBy } from "../model/tree.ts";

const CONNECTION: Record<string, string> = {
  starting: "Starting", connecting: "Connecting", online: "Connected", offline: "Offline: showing what is stored on this device",
  signed_out: "Signed out", too_old: "This build is too old for the server",
};

/**
 * Settings' Home tabs (2.45): the tabs in their order, each with left and right, saved on the server so the Android app
 * shows them in the same order (Alan, 2026-12-21). Only there while the instance has machine tabs.
 */
function TabOrder() {
  const app = useApp();
  if (!app.tree.hasSystem() || !app.store.settings?.tab_order) return null;
  const modes = app.tree.modes();
  return (
    <>
      <div class="section">Tabs</div>
      {modes.map((mode, i) => (
        <div class="kv tab-order" key={mode} data-mode={mode}>
          <span>{app.tree.systemTopic(mode)?.title ?? "Agents"}</span>
          <span class="choices">
            <button class="pill small" aria-label={`Move ${mode} left`} title="Move left" disabled={i === 0}
              onClick={() => app.setTabOrder(movedBy(modes, mode, -1))}>←</button>
            <button class="pill small" aria-label={`Move ${mode} right`} title="Move right" disabled={i === modes.length - 1}
              onClick={() => app.setTabOrder(movedBy(modes, mode, 1))}>→</button>
          </span>
        </div>
      ))}
    </>
  );
}

/**
 * Settings' pinned models (2.24): the pinned ones, the rest behind "More models" like every picker; expanded,
 * every model (the pinned first) in a bounded box that scrolls. A tap pins one (last) or unpins it; "Reorder"
 * shows them as a list to put in order instead (Alan, 2026-12-27).
 */
function PinnedModels() {
  const app = useApp();
  const [reordering, setReordering] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => { void app.loadModels(); }, []);
  const pins = app.store.settings?.pinned_models;
  if (!pins) return <div class="kv"><span class="meta">This server does not pin models.</span></div>;
  const list = app.models;
  const byValue = new Map(list.map((m) => [m.value, m]));
  const pinned = pins.map((v) => byValue.get(v) ?? { value: v, label: v, backend: "" });
  const rest = list.filter((m) => !pins.includes(m.value));
  const shown = expanded || !pinned.length ? [...pinned, ...rest] : pinned;
  const save = (next: string[] | null) => {
    setError("");
    app.requests.patchSettings({ pinned_models: next })
      .then(() => app.loadModels({ force: true }))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };
  if (reordering) return <PinnedModelOrder pins={pins} name={(v) => byValue.get(v) ?? { value: v, label: v, backend: "" }} onDone={() => setReordering(false)} />;
  return (
    <>
      <div class="kv pinned-models"><span>Pinned</span><span class={"choices model-choices" + (expanded ? " expanded" : "")}>
        {shown.map((m) => {
          const on = pins.includes(m.value);
          return (
            <button key={m.value} class={"pill small" + (on ? " primary" : "")} aria-pressed={on} title={`${m.label} (${m.value})`}
              onClick={() => save(on ? pins.filter((v) => v !== m.value) : [...pins, m.value])}>
              <ModelLabel option={m} />
            </button>
          );
        })}
        {pinned.length > 0 && (rest.length > 0 || expanded) && (
          <button class="pill small model-more" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
            {expanded ? "Fewer models" : `More models (${rest.length})`}
          </button>
        )}
        {pins.length > 1 && <button class="pill small model-more" onClick={() => setReordering(true)}>Reorder</button>}
        <button class="pill small model-more" onClick={() => save(null)}>Default</button>
      </span></div>
      {error && <div class="kv"><span class="meta">{error}</span></div>}
    </>
  );
}

/**
 * The pinned models as a list, each with up and down. A move shows at once and is saved after the ones before it,
 * so quick taps add up; if Claub refuses one, the order it has shows again.
 */
function PinnedModelOrder({ pins, name, onDone }: { pins: string[]; name: (value: string) => ModelOption; onDone: () => void }) {
  const app = useApp();
  const [draft, setDraft] = useState<string[] | null>(null);
  const [error, setError] = useState("");
  const latest = useRef<string[] | null>(null);
  const saving = useRef<Promise<void>>(Promise.resolve());
  const order = draft ?? pins;
  const move = (value: string, step: number) => {
    const next = movedBy(latest.current ?? pins, value, step);
    latest.current = next;
    setDraft(next);
    setError("");
    saving.current = saving.current
      .then(() => app.requests.patchSettings({ pinned_models: next }))
      .catch((e) => setError(`Couldn't save the order: ${e instanceof Error ? e.message : String(e)}`))
      .then(() => {
        if (latest.current !== next) return; // a later move is on its way
        latest.current = null;
        setDraft(null);
      });
  };
  return (
    <>
      <div class="kv pinned-order-head"><span>Pinned, in order</span><button class="pill small primary" onClick={onDone}>Done</button></div>
      {order.map((value, i) => {
        const m = name(value);
        return (
          <div class="kv pinned-order" key={value} data-model={value}>
            <span title={`${m.label} (${value})`}><ModelLabel option={m} /></span>
            <span class="choices">
              <button class="pill small" aria-label={`Move ${m.label} up`} title="Move up" disabled={i === 0} onClick={() => move(value, -1)}>↑</button>
              <button class="pill small" aria-label={`Move ${m.label} down`} title="Move down" disabled={i === order.length - 1} onClick={() => move(value, 1)}>↓</button>
            </span>
          </div>
        );
      })}
      {error && <div class="kv"><span class="meta">{error}</span></div>}
    </>
  );
}

/**
 * Settings' default effort per model (2.27): shows pinned models plus any model with a default set
 * (the rest behind "More"); tapping an effort pill assigns it, tapping the active one clears it.
 */
function ModelEfforts() {
  const app = useApp();
  const [expanded, setExpanded] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => { void app.loadModels(); }, []);
  const efforts = app.store.settings?.model_efforts;
  if (!efforts) return null;
  const pins = app.store.settings?.pinned_models ?? [];
  const list = app.models;
  const byValue = new Map(list.map((m) => [m.value, m]));
  const extras = Object.keys(efforts).filter((v) => !byValue.has(v)).map((v) => ({ value: v, label: v, backend: "", pinned: false }));
  const all = [...list, ...extras];
  const primary = all.filter((m) => m.pinned || pins.includes(m.value) || m.value in efforts);
  const rest = all.filter((m) => !primary.includes(m));
  const shown = expanded || !primary.length ? all : primary;
  const setEffort = (model: string, level: string | null) => {
    setError("");
    app.requests.patchSettings({ model_efforts: { [model]: level } })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };
  return (
    <>
      {shown.map((m) => {
        const cur = efforts[m.value] ?? null;
        return (
          <div class="kv model-effort-row" key={m.value} data-model={m.value}>
            <span title={`${m.label} (${m.value})`}><ModelLabel option={m} /></span>
            <EffortChoices current={cur} onPick={(level) => setEffort(m.value, cur === level ? null : level)} />
          </div>
        );
      })}
      {primary.length > 0 && (rest.length > 0 || expanded) && (
        <div class="kv"><span /><button class="pill small model-more" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {expanded ? "Fewer models" : `More models (${rest.length})`}
        </button></div>
      )}
      {error && <div class="kv"><span class="meta">{error}</span></div>}
    </>
  );
}

/** The key this browser encrypts secrets for (2.54), to compare with the one Claub logs at its start. */
function SecretKey() {
  const [text, setText] = useState("none yet: the first secret you enter here sets it");
  useEffect(() => {
    const key = trustedKey();
    if (key) void fingerprint(key).then(setText, () => setText("unreadable"));
  }, []);
  return <div class="kv words" data-secret-key><span>Encryption key for secrets</span><span>{text}</span></div>;
}

export function Settings() {
  const app = useApp();
  const [devices, setDevices] = useState<Device[] | null>(null);
  const s = app.store.settings, server = app.store.server;
  const [push, setPush] = useState(pushState(server?.capabilities));
  const [pushError, setPushError] = useState("");
  const load = () => app.api.get("/devices", "DevicesResponse").then((r) => setDevices(r.devices)).catch(() => setDevices([]));
  useEffect(() => void load(), []);
  // Turning notifications on or off here, or removing a device: then the row and the list say what is so now.
  const change = (work: () => Promise<unknown>) => {
    setPushError("");
    void work()
      .catch((e) => setPushError(e instanceof ApiError || e instanceof NetworkError ? e.message : "The browser refused: " + (e instanceof Error ? e.message : String(e))))
      .then(() => { setPush(pushState(app.store.server?.capabilities)); return load(); });
  };
  const mine = deviceId();
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Settings">
        <div class="pickertitle">Settings</div>
        <div class="settingslist">
          <div class="section">Connection</div>
          <div class="kv"><span>State</span><span>{CONNECTION[app.store.conn]}</span></div>
          <div class="kv"><span>Instance</span><span>{server ? `${server.instance} · protocol ${server.protocol.major}.${server.protocol.minor}` : "unknown"}</span></div>
          <div class="kv"><span>Waiting to send</span><span>{app.store.outbox.filter((o) => o.state === "pending").length}</span></div>
          <SecretKey />
          <div class="section">Look</div>
          <div class="kv"><span>Theme</span><span class="choices">
            {(["system", "dark", "light"] as const).map((t) => <button class={"pill small" + (app.saved.theme === t ? " primary" : "")} onClick={() => { app.saved.theme = t; app.save(); app.applyTheme(); }}>{t}</button>)}
          </span></div>
          <div class="kv keyhint"><span>Relative row numbers</span><span class="choices">
            <button class={"pill small" + (app.saved.numbers ? " primary" : "")} onClick={() => app.act("numbers")}>{app.saved.numbers ? "on" : "off"}</button>
          </span></div>
          <TabOrder />
          <div class="section">Notifications</div>
          <div class="kv words" data-push={push.on ? "on" : "off"}><span>This browser</span><span>{push.text}{" "}
            {push.canEnable && <button class="pill small" onClick={() => change(() => enablePush(app.api))}>Turn on</button>}
            {push.on && <button class="pill small" onClick={() => change(() => disablePush(app.api))}>Turn off</button>}
          </span></div>
          {pushError && <div class="kv"><span class="meta">{pushError}</span></div>}
          <div class="kv"><span>Quiet hours</span><span>{s?.quiet_hours ? `${s.quiet_hours.start} to ${s.quiet_hours.end}, at most ${s.quiet_hours.ceiling}` : "none"}</span></div>
          <div class="kv words"><span>Escalation</span><span>{s ? `bubble to nag ${Math.round(s.escalation.bubble_to_nag_s / 60)}\u00a0min\u00a0· nag to call ${Math.round(s.escalation.nag_to_call_s / 60)}\u00a0min\u00a0· snooze ${Math.round(s.escalation.snooze_s / 60)}\u00a0min` : ""}</span></div>
          <div class="kv"><span>Loudest step</span><span>{s?.default_ceiling ?? ""}</span></div>
          <div class="section">Models</div>
          <PinnedModels />
          <div class="section">Default effort by model</div>
          <ModelEfforts />
          <div class="section">Devices</div>
          {devices === null ? <div class="kv"><span class="meta">Loading…</span></div>
            : devices.length === 0 ? <div class="kv"><span class="meta">No device is registered for notifications.</span></div>
            : devices.map((d) => <div class="kv device" key={d.id}><span>{d.name || "Unnamed"}{d.id === mine ? " (this browser)" : ""}</span><span class="meta">{d.kind === "webpush" ? "browser" : "phone"} · {d.client ?? "unknown client"} · push {d.push}{" "}
              <button class="pill small" aria-label={`Remove ${d.name}`} onClick={() => { if (window.confirm(d.kind === "webpush" ? `Stop notifications in ${d.name || "this browser"}?` : `Remove ${d.name || "this phone"}? It gets no notifications, reminders or calls until its app registers again.`)) change(() => d.id === mine ? disablePush(app.api) : app.api.request("DELETE", `/devices/${d.id}`, null)); }}>Remove</button></span></div>)}
        </div>
        <div class="dialogfoot"><span class="meta keyhint">Space f h lists every key</span><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}
