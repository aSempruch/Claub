// What is drawn over the panes: the which-key menu, one-line prompts, the row menu, topic
// settings and Settings.
import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { Device, Json, LogEntry } from "@protocol";
import { ApiError, NetworkError } from "../data/api.ts";
import type { Outgoing } from "../data/db.ts";
import { stamp } from "../model/fmt.ts";
import { modelChoiceFor, modelDefaultEffort, modelProvider, pickOrFollow, resolveDefaultEffort, shortModelLabel, visibleModels } from "../model/modelinfo.ts";
import { GROUPS, keyDef, showKey } from "../keys/keymap.ts";
import type { App, Overlay } from "./app.ts";
import { useApp } from "./hooks.ts";
import { deviceId, disablePush, enablePush, pushState } from "../push.ts";
import { NOTIFY_WORDS, PALETTE, PathText, tint } from "./parts.tsx";
import { Chevron, Mic, ModelMark } from "./icons.tsx";
import { DictationBar } from "./Dictation.tsx";
import { typedBack } from "../dictate/dictations.ts";

/** What can follow the keys typed so far; appears after a short pause, as which-key does. */
export function WhichKey() {
  const app = useApp();
  const state = app.keyState;
  if (!state.menu || !state.pending.length) return null;
  const entries = app.keys.menuEntries(state.pending);
  const prefix = state.pending.join("");
  return (
    <div class="whichkey" role="menu" aria-label="Keys">
      <div class="wkhead"><kbd>{state.pending.map(showKey).join(" ")}</kbd><span>{GROUPS[prefix] ?? ""}</span><span class="grow" /><span class="meta">Esc closes · Backspace goes back</span></div>
      <div class="wkgrid">
        {entries.filter((e) => !e.action || app.offers(e.action)).map((e) => (
          <button key={e.key} class={e.action ? "" : "group"} role="menuitem" onClick={() => app.keys.press(e.key)}>
            <kbd>{showKey(e.key)}</kbd>
            <span>{e.action ? keyDef(e.action)?.label : `+${GROUPS[e.prefix.join("")] ?? "more"}`}</span>
          </button>
        ))}
      </div>
    </div>
  );
}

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

/** Clickable model pills from `GET /models` (Claude, Gemini, `agy/…`), shared by conversation prompt, draft and topic settings.
 *  The pinned ones (2.24) show; the rest wait behind a "More" pill. */
export function ModelChoices(props: { current: string | null; onPick: (value: string) => void; clearLabel?: string; onClear?: () => void; topic?: string | null }) {
  const app = useApp();
  useEffect(() => { void app.loadModels(); }, []);
  const [expanded, setExpanded] = useState(false);
  const list = app.models;
  if (!list.length && !props.clearLabel) return null;
  const { shown, more } = visibleModels(list, props.current, expanded);
  const pins = list.some((m) => m.pinned);
  return (
    <span class="choices model-choices">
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

/** A model pill's label: its provider's mark (when known), then its short name. */
function ModelLabel(props: { option: { value: string; label: string } }) {
  const provider = modelProvider(props.option.value);
  return <>{provider && <ModelMark provider={provider} />}{shortModelLabel(props.option)}</>;
}

function Prompt(props: { overlay: Extract<Overlay, { kind: "prompt" }> }) {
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
          <span class="meta">Enter: {o.action.toLowerCase()} · Esc cancels</span><span class="grow" />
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

/**
 * A conversation's model and effort together (the header's model, or the menu's "Model and effort"): the same
 * pills as a new conversation's. Each click applies at once; the default's pill (dashed) goes back to the
 * topic's. A model with a default effort in Settings (2.27) brings it along: the conversation's own effort is
 * cleared in the same PATCH.
 */
function ModelEffort(props: { convId: string }) {
  const app = useApp();
  const conv = app.store.conversations.get(props.convId);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); app.closeOverlay(); } };
    window.addEventListener("keydown", keys, true);
    return () => window.removeEventListener("keydown", keys, true);
  }, []);
  if (!conv) return null;
  const resolved = app.store.topics.get(conv.topic_id)?.resolved;
  const topicModel = typeof resolved?.model?.value === "string" ? resolved.model.value : null;
  const efforts = app.store.settings?.model_efforts;
  const topicChoice = modelChoiceFor(app.models, topicModel);
  const shownModel = (conv.model_override && (modelChoiceFor(app.models, conv.model_override) ?? conv.model_override)) || topicChoice;
  const defaultEffort = resolveDefaultEffort({ draftModel: conv.model_override, topicModel, resolvedEffort: resolved?.effort, modelEfforts: efforts });
  const shownEffort = conv.effort_override || defaultEffort;
  const patch = (p: { model_override?: string | null; effort_override?: string | null }) => app.run(() => app.sync.patchConversation(conv.id, p));
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog prompt-dialog model-effort" role="dialog" aria-label="Model and effort">
        <div class="pickertitle">Model and effort</div>
        <div class="draft-models">
          <ModelChoices current={shownModel} topic={topicChoice} onPick={(v) => {
            const own = pickOrFollow(v, topicChoice, shownModel === v);
            if (own === (conv.model_override ?? null)) return; // already its model: its effort stays
            const paired = own !== null && modelDefaultEffort(own, efforts) !== null && !!conv.effort_override;
            patch(paired ? { model_override: own, effort_override: null } : { model_override: own });
          }} />
        </div>
        <div class="startsin" aria-label="Effort">
          <span class="meta">Effort</span>
          <EffortChoices current={shownEffort} topic={defaultEffort} onPick={(v) => patch({ effort_override: pickOrFollow(v, defaultEffort, shownEffort === v) })} />
        </div>
        <div class="dialogfoot">
          <span class="meta">Dashed: the default (the topic's, or the model's effort) · Esc closes</span><span class="grow" />
          <button class="pill" onClick={() => { app.overlay = null; app.act("conversation-model", null, { convId: conv.id }); app.redraw(); }}>Other model…</button>
          <button class="pill primary" onClick={() => app.closeOverlay()}>Done</button>
        </div>
      </div>
    </div>
  );
}

function Menu(props: { overlay: Extract<Overlay, { kind: "menu" }> }) {
  const app = useApp();
  const o = props.overlay;
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (app.wide) box.current?.querySelector("button")?.focus(); // on a phone's sheet the first item would look chosen
  }, []);
  const x = Math.min(o.x, window.innerWidth - 240), y = Math.min(o.y, window.innerHeight - o.items.length * 34 - 20);
  return (
    // On a narrow window the menu is a sheet along the bottom edge, wherever it was asked for.
    <div class={"scrim" + (app.wide ? " clear" : " sheetscrim")} onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class={"menu" + (app.wide ? "" : " sheet")} ref={box} role="menu" style={app.wide ? { left: `${Math.max(8, x)}px`, top: `${Math.max(8, y)}px` } : undefined}
        onKeyDown={(e) => {
          const buttons = [...(box.current?.querySelectorAll("button") ?? [])];
          const at = buttons.indexOf(document.activeElement as HTMLButtonElement);
          if (e.key === "ArrowDown" || e.key === "j") { e.preventDefault(); buttons[Math.min(buttons.length - 1, at + 1)]?.focus(); }
          else if (e.key === "ArrowUp" || e.key === "k") { e.preventDefault(); buttons[Math.max(0, at - 1)]?.focus(); }
        }}>
        {o.items.map((item) => {
          const keys = keyDef(item.action)?.keys[0];
          return (
            <button role="menuitem" onClick={() => { app.overlay = null; app.act(item.action, null, o.context); app.redraw(); }}>
              <span>{item.label}</span>{keys && <kbd aria-hidden="true">{keys.replace("<leader>", "␣ ")}</kbd>}
            </button>
          );
        })}
      </div>
    </div>
  );
}

const CHOICES: Record<string, string[]> = { notify: ["all", "needs_you", "none"], ceiling: ["quiet", "bubble", "nag", "call"], effort: [...EFFORTS] };
const KNOWN = ["color", "emoji", "notify", "ceiling", "grants", "model", "effort", "start_dir", "ephemeral"];
const NAMES: Record<string, string> = { color: "Colour", notify: "Notify", ceiling: "Loudest step", model: "Model", effort: "Effort", browser_profile: "Browser profile", heartbeat: "Heartbeat", grants: "Connections", voice: "Voice", skills: "Skills", avatar: "Picture", start_dir: "Starts in", emoji: "Emoji", ephemeral: "Ephemeral conversations" };

function show(value: Json): string {
  if (value === null || value === undefined) return "none";
  if (typeof value === "string") return value;
  const text = JSON.stringify(value);
  return text === "{}" ? "none" : text;
}

/** A checkbox that Enter toggles too (Space does natively; the leader key leaves a dialog's fields alone). */
function Check(props: { label: string; checked: boolean; mixed?: boolean; onToggle: () => void; data: Record<string, string> }) {
  return (
    <label class="check">
      <input type="checkbox" checked={props.checked} indeterminate={!!props.mixed} {...props.data} onChange={props.onToggle}
        onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); props.onToggle(); } }} />
      {props.label.replace(/[_-]/g, " ")}
    </label>
  );
}

/**
 * The connections (MCP servers) a topic's agent may use, each a checkbox that unfolds to its tools. The
 * choices are what its parent has (``tools``: the server works out what the parent allows); a topic can
 * only narrow them. No grants anywhere above means every one. A connection with every tool is `*`, with
 * some the list of them; unchecking every tool takes the connection away.
 */
function Connections(props: { grantable: string[]; tools: Record<string, string[]>; value: Json; set: (value: Json) => void }) {
  const { grantable, tools, value, set } = props;
  const [open, setOpen] = useState<string[]>([]);
  if (!grantable.length) return <span class="readonly">none available</span>;
  const all = value === null || value === undefined;
  const own: Record<string, Json> = value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, Json>) : {};
  const rules = (name: string): string[] | null => all ? ["*"] : Array.isArray(own[name]) ? (own[name] as string[]) : null;
  const has = (name: string, tool: string) => !!rules(name)?.some((r) => r === "*" || r === tool);
  const full = (name: string) => !!rules(name)?.includes("*") || ((tools[name] ?? []).length > 0 && (tools[name] ?? []).every((tool) => has(name, tool)));
  // None of a connection is [], never a missing key: a connection of the user's own config is allowed where no topic names it.
  const write = (name: string, next: string[]) => {
    const grants: Record<string, Json> = all ? Object.fromEntries(grantable.map((n) => [n, ["*"]])) : { ...own };
    grants[name] = next;
    set(grants);
  };
  const toggleTool = (name: string, tool: string) => {
    const available = tools[name] ?? [];
    const now = rules(name)?.includes("*") ? available : (rules(name) ?? []);
    const next = has(name, tool) ? now.filter((t) => t !== tool) : [...now, tool].sort();
    write(name, next.length && available.every((t) => next.includes(t)) ? ["*"] : next);
  };
  return (
    <div class="connections">
      {grantable.map((name) => {
        const expanded = open.includes(name);
        return (
          <div key={name}>
            <button class="arrow" aria-expanded={expanded} aria-label={`${expanded ? "Hide" : "Show"} ${name} tools`}
              onClick={() => setOpen(expanded ? open.filter((n) => n !== name) : [...open, name])}><Chevron open={expanded} size={12} /></button>
            <Check label={name} checked={full(name)} mixed={!!rules(name)?.length && !full(name)} data={{ "data-connection": name }}
              onToggle={() => write(name, full(name) ? [] : ["*"])} />
            {expanded && (
              <div class="tools">
                {(tools[name] ?? []).length
                  ? (tools[name] ?? []).map((tool) => <Check key={tool} label={tool} checked={has(name, tool)} data={{ "data-tool": tool }} onToggle={() => toggleTool(name, tool)} />)
                  : <span class="meta">tools appear after first use</span>}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

/** Where a setting's value comes from: this topic, an ancestor (in its colour), or the instance default. */
function From(props: { app: App; topicId: string; source: string | null | undefined }) {
  const { app, topicId, source } = props;
  if (source === topicId) return <span class="from here">set here</span>;
  const t = source ? app.store.topics.get(source) : undefined;
  if (!t || t.root) return <span class="from">the default</span>;
  return <span class="from">from <span style={{ color: tint(app.tree.color(t)) }}>{t.title}</span></span>;
}

/** Each setting's value and where it is inherited from; the topic's own value can be set or cleared. */
function TopicSettings(props: { topicId: string }) {
  const app = useApp();
  const t = app.store.topics.get(props.topicId);
  if (!t) return null;
  const set = (key: string, value: Json) => app.run(() => app.sync.patchTopic(t.id, { settings: { [key]: value } }));
  const keys = [...new Set([...KNOWN, ...Object.keys(t.resolved), ...Object.keys(t.settings)])];
  const color = app.tree.color(t);
  const act = (id: string) => () => { app.overlay = null; app.act(id, null, { topicId: t.id }); app.redraw(); };
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Topic settings">
        <div class="pickertitle">Topic settings</div>
        <div class="dialoghead"><PathText path={app.tree.path(t.id)} /></div>
        <div class="settingslist">
          {keys.map((key) => {
            const own = key in t.settings;
            const rawValue = t.resolved[key]?.value ?? null;
            const topicModel = typeof t.resolved["model"]?.value === "string" ? t.resolved["model"].value : null;
            const modelEffort = key === "effort" && !own && !t.resolved[key]?.from
              ? modelDefaultEffort(topicModel, app.store.settings?.model_efforts)
              : null;
            const value = modelEffort ?? rawValue;
            // A top-level topic's grants are the ceiling; clearing them would mean every connection.
            const editable = KNOWN.includes(key) && !(key === "grants" && app.store.topics.get(t.parent_id ?? "")?.root);
            return (
              <div class={"setting" + (own ? " own" : "")} key={key} data-setting={key}>
                <div class="name">{NAMES[key] ?? key.replace(/_/g, " ")}</div>
                <div class="value">
                  {key === "color" ? (
                    <span class="swatches">
                      {PALETTE.map((c) => (
                        <button class={"sw" + (color === c ? " on" : "")} style={{ background: tint(c) }} title={c} aria-label={c} aria-pressed={color === c} onClick={() => set("color", c)} />
                      ))}
                      {color === "unknown" && <span class="meta">a colour this version does not know</span>}
                    </span>
                  ) : CHOICES[key] ? (
                    <span class="choices">
                      {CHOICES[key].map((c) => <button class={"pill small" + (value === c ? " primary" : "")} aria-pressed={value === c} onClick={() => set(key, c)}>{key === "notify" ? NOTIFY_WORDS[c] : key === "effort" ? (EFFORT_LABELS[c] ?? c) : c}</button>)}
                    </span>
                  ) : key === "ephemeral" ? (
                    <span class="choices" title="New conversations here stay out of Recent and are deleted a day after they go quiet, unless kept">
                      {([true, false] as const).map((on) => <button class={"pill small" + ((value === true) === on ? " primary" : "")} aria-pressed={(value === true) === on} onClick={() => set("ephemeral", on)}>{on ? "on" : "off"}</button>)}
                    </span>
                  ) : key === "grants" ? (
                    <Connections grantable={t.grantable} tools={t.tools ?? {}} value={value} set={(v) => set("grants", v)} />
                  ) : key === "model" ? (
                    <div class="model-field">
                      <ModelChoices current={typeof value === "string" ? value : null} onPick={(v) => set("model", v)} />
                      <input key={`model:${show(value)}`} defaultValue={typeof value === "string" ? value : ""} aria-label={NAMES[key]} spellcheck={false}
                        placeholder="custom model id"
                        onKeyDown={(e) => {
                          if (e.key !== "Enter") return;
                          const v = (e.target as HTMLInputElement).value.trim();
                          set("model", v ? v : null);
                        }} />
                    </div>
                  ) : key === "start_dir" || key === "emoji" ? (
                    <input key={`${key}:${show(value)}`} defaultValue={typeof value === "string" ? value : ""} aria-label={NAMES[key]} spellcheck={false}
                      placeholder={key === "start_dir" ? "default" : "none"}
                      onKeyDown={(e) => {
                        if (e.key !== "Enter") return;
                        const v = (e.target as HTMLInputElement).value.trim();
                        set(key, v ? v : null);
                      }} />
                  ) : <span class="readonly" title={editable ? "" : "Shown as it is; set by asking the agent or in Claub's config"}>{show(value)}</span>}
                </div>
                {modelEffort ? <span class="from">model default</span> : <From app={app} topicId={t.id} source={t.resolved[key]?.from ?? (own ? t.id : null)} />}
                {own && editable ? <button class="link" onClick={() => set(key, null)} aria-label={`Clear ${NAMES[key] ?? key}`}>Clear</button> : <span />}
              </div>
            );
          })}
          <div class="section">Topic</div>
          <div class="kv"><span>Title</span><span>{t.title} <button class="pill small" onClick={act("topic-rename")}>Rename</button></span></div>
          <div class="kv"><span>Place</span><span><button class="pill small" onClick={act("topic-move")}>Move</button> <button class="pill small" onClick={act("topic-new")}>New child topic</button></span></div>
          <div class="kv"><span>Lock</span><span>{t.locked ? "locked: it cannot be deleted" : "not locked"} <button class="pill small" onClick={act("topic-lock")}>{t.locked ? "Unlock" : "Lock"}</button></span></div>
          <div class="kv"><span>State</span><span>{t.state} <button class="pill small" onClick={act("topic-close")}>{t.state === "closed" ? "Reopen" : "Close"}</button></span></div>
          {app.can("instructions") && <div class="kv"><span>Instructions</span><span><button class="pill small" onClick={act("topic-instructions")}>Open TOPIC.md</button></span></div>}
          <div class="kv"><span>Log</span><span><button class="pill small" onClick={act("topic-log")}>What changed</button></span></div>
        </div>
        <div class="dialogfoot"><span class="meta">Emoji, model: type and press Enter (empty clears) · Tab moves · Esc closes</span><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}

const ACTIONS: Record<string, string> = { create: "created", rename: "renamed", set: "set", lock: "locked", unlock: "unlocked", move: "moved", close: "closed", reopen: "reopened", promote: "made from a conversation" };

/** The topic log: what changed, when and by whom, newest first. */
function TopicLog(props: { topicId: string }) {
  const app = useApp();
  const t = app.store.topics.get(props.topicId);
  const [entries, setEntries] = useState<LogEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    app.sync.topicLog(props.topicId).then(setEntries).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, [props.topicId, t?.seq]);
  const now = app.store.serverNow();
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Topic log">
        <div class="pickertitle">Topic log</div>
        <div class="dialoghead">{t && <PathText path={app.tree.path(t.id)} />}</div>
        <div class="settingslist log">
          {error ? <div class="empty">{error}</div> : entries === null ? <div class="empty">Loading…</div> : entries.length === 0 ? <div class="empty">Nothing has changed yet.</div>
            : entries.map((e, i) => (
              <div class="logentry" key={i}>
                <span class="meta">{stamp(e.at, now, app.store.skew)}</span>
                <span class="what">
                  <b>{ACTIONS[e.action] ?? e.action}</b>
                  {e.key && <> {NAMES[e.key] ?? e.key}</>}
                  {(e.before !== null || e.after !== null) && e.action !== "lock" && e.action !== "unlock" && (
                    <span class="change">{e.before !== null && <><s>{show(e.before)}</s> → </>}{show(e.after)}</span>
                  )}
                </span>
                <span class="meta">{e.actor}</span>
              </div>
            ))}
        </div>
        <div class="dialogfoot"><span class="meta">Newest first · Esc closes</span><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}

const CAP = 4096;
const bytes = (text: string) => new TextEncoder().encode(text).length;
const kb = (n: number) => (n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`);

type Editing =
  | { step: "loading" }
  | { step: "failed"; message: string }
  | { step: "edit"; base: string; etag: string | null; cap: number; saving: boolean; error: string | null }
  | { step: "conflict"; theirs: string; etag: string | null; cap: number };

/** A topic's instructions (`TOPIC.md`): plain text, its size against the cap, saved with `If-Match`. */
function Instructions(props: { topicId: string }) {
  const app = useApp();
  const t = app.store.topics.get(props.topicId);
  const [state, setState] = useState<Editing>({ step: "loading" });
  const [text, setText] = useState("");
  const [leaving, setLeaving] = useState(false);
  const box = useRef<HTMLTextAreaElement>(null);
  const load = () => {
    setState({ step: "loading" });
    app.sync.getInstructions(props.topicId).then((r) => {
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
    app.sync.putInstructions(props.topicId, mine, etag).then((r) => {
      setText(r.text);
      setState({ step: "edit", base: r.text, etag: r.etag, cap: r.overCap ?? CAP, saving: false, error: null });
      app.say("Instructions saved.");
    }).catch(async (e) => {
      if (e instanceof ApiError && e.status === 412) {
        // Changed underneath: show both, and let him choose.
        try {
          const now = await app.sync.getInstructions(props.topicId);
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
          {leaving ? <span class="danger">Unsaved changes. Esc again discards them.</span>
            : state.step === "conflict" ? <span class="meta">Keep yours replaces theirs; use theirs drops your edit</span>
            : <span class="meta">Ctrl-s saves · Esc closes</span>}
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

const CONNECTION: Record<string, string> = {
  starting: "Starting", connecting: "Connecting", online: "Connected", offline: "Offline: showing what is stored on this device",
  signed_out: "Signed out", too_old: "This build is too old for the server",
};

/**
 * Settings' pinned models (2.24): every model, the pinned first; a tap pins one (last) or unpins it.
 * Every picker shows the pinned ones and puts the rest behind "More".
 */
function PinnedModels() {
  const app = useApp();
  const [error, setError] = useState("");
  useEffect(() => { void app.loadModels(); }, []);
  const pins = app.store.settings?.pinned_models;
  if (!pins) return <div class="kv"><span class="meta">This server does not pin models.</span></div>;
  const list = app.models;
  const byValue = new Map(list.map((m) => [m.value, m]));
  const ordered = [...pins.map((v) => byValue.get(v) ?? { value: v, label: v, backend: "" }), ...list.filter((m) => !pins.includes(m.value))];
  const save = (next: string[] | null) => {
    setError("");
    app.sync.patchSettings({ pinned_models: next })
      .then(() => app.loadModels({ force: true }))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };
  return (
    <>
      <div class="kv pinned-models"><span>Pinned</span><span class="choices">
        {ordered.map((m) => {
          const on = pins.includes(m.value);
          return (
            <button key={m.value} class={"pill small" + (on ? " primary" : "")} aria-pressed={on} title={`${m.label} (${m.value})`}
              onClick={() => save(on ? pins.filter((v) => v !== m.value) : [...pins, m.value])}>
              <ModelLabel option={m} />
            </button>
          );
        })}
        <button class="pill small model-more" onClick={() => save(null)}>Default</button>
      </span></div>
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
    app.sync.patchSettings({ model_efforts: { [model]: level } })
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

function Settings() {
  const app = useApp();
  const [devices, setDevices] = useState<Device[] | null>(null);
  const s = app.store.settings, server = app.store.server;
  const [push, setPush] = useState(pushState(server?.capabilities));
  const [pushError, setPushError] = useState("");
  const load = () => app.sync.api.get("/devices", "DevicesResponse").then((r) => setDevices(r.devices)).catch(() => setDevices([]));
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
          <div class="section">Look</div>
          <div class="kv"><span>Theme</span><span class="choices">
            {(["system", "dark", "light"] as const).map((t) => <button class={"pill small" + (app.saved.theme === t ? " primary" : "")} onClick={() => { app.saved.theme = t; app.save(); app.applyTheme(); }}>{t}</button>)}
          </span></div>
          <div class="kv"><span>Relative row numbers</span><span class="choices">
            <button class={"pill small" + (app.saved.numbers ? " primary" : "")} onClick={() => app.act("numbers")}>{app.saved.numbers ? "on" : "off"}</button>
          </span></div>
          <div class="section">Notifications</div>
          <div class="kv" data-push={push.on ? "on" : "off"}><span>This browser</span><span>{push.text}{" "}
            {push.canEnable && <button class="pill small" onClick={() => change(() => enablePush(app.sync.api))}>Turn on</button>}
            {push.on && <button class="pill small" onClick={() => change(() => disablePush(app.sync.api))}>Turn off</button>}
          </span></div>
          {pushError && <div class="kv"><span class="meta">{pushError}</span></div>}
          <div class="kv"><span>Quiet hours</span><span>{s?.quiet_hours ? `${s.quiet_hours.start} to ${s.quiet_hours.end}, at most ${s.quiet_hours.ceiling}` : "none"}</span></div>
          <div class="kv"><span>Escalation</span><span>{s ? `bubble to nag ${Math.round(s.escalation.bubble_to_nag_s / 60)} min · nag to call ${Math.round(s.escalation.nag_to_call_s / 60)} min · snooze ${Math.round(s.escalation.snooze_s / 60)} min` : ""}</span></div>
          <div class="kv"><span>Loudest step</span><span>{s?.default_ceiling ?? ""}</span></div>
          <div class="section">Models</div>
          <PinnedModels />
          <div class="section">Default effort by model</div>
          <ModelEfforts />
          <div class="section">Devices</div>
          {devices === null ? <div class="kv"><span class="meta">Loading…</span></div>
            : devices.length === 0 ? <div class="kv"><span class="meta">No device is registered for notifications.</span></div>
            : devices.map((d) => <div class="kv device" key={d.id}><span>{d.name || "Unnamed"}{d.id === mine ? " (this browser)" : ""}</span><span class="meta">{d.kind === "webpush" ? "browser" : "phone"} · {d.client ?? "unknown client"} · push {d.push}{" "}
              <button class="pill small" aria-label={`Remove ${d.name}`} onClick={() => { if (window.confirm(d.kind === "webpush" ? `Stop notifications in ${d.name || "this browser"}?` : `Remove ${d.name || "this phone"}? It gets no notifications, reminders or calls until its app registers again.`)) change(() => d.id === mine ? disablePush(app.sync.api) : app.sync.api.request("DELETE", `/devices/${d.id}`, null)); }}>Remove</button></span></div>)}
        </div>
        <div class="dialogfoot"><span class="meta">Space f h lists every key</span><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}

/** A picture from a message, as large as the window allows; a click outside it or Esc closes it. */
/**
 * The sends the server refused (4xx), each with where it was written, why, Retry and Discard. Its
 * conversation shows the same, but may be out of reach: a new conversation in a topic closed since.
 */
function NotSent() {
  const app = useApp();
  const refused = app.store.outbox.filter((o) => o.state === "failed");
  useEffect(() => { if (!refused.length) app.closeOverlay(); }, [refused.length]);
  const place = (o: Outgoing) => {
    if (o.kind === "route") return "Ask";
    if (o.kind === "conversation") return `New conversation in ${o.topic_id ? app.store.topics.get(o.topic_id)?.title ?? "a topic" : "a topic"}`;
    const c = o.conversation_id ? app.store.conversations.get(o.conversation_id) : undefined;
    return c?.title || "A conversation";
  };
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Not sent">
        <div class="pickertitle">Not sent</div>
        <div class="settingslist">
          {refused.map((o) => (
            <div class="notsent" key={o.client_id}>
              <div class="meta">{place(o)}</div>
              {o.text && <div class="bubble">{o.text}</div>}
              <div class="sendstate danger">
                {o.error}
                <button class="link" onClick={() => app.sync.retrySend(o.client_id)}>Retry</button>
                <button class="link" onClick={() => app.sync.discardSend(o.client_id)}>Discard</button>
              </div>
            </div>
          ))}
        </div>
        <div class="dialogfoot"><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}

function ImageViewer(props: { name: string; url: string }) {
  const app = useApp();
  useEffect(() => {
    const keys = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); app.closeOverlay(); } };
    window.addEventListener("keydown", keys, true);
    return () => window.removeEventListener("keydown", keys, true);
  }, []);
  return (
    <div class="scrim imagescrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="imageviewer" role="dialog" aria-label={props.name}>
        <img src={props.url} alt={props.name} onClick={() => app.closeOverlay()} />
        <div class="imagefoot">
          <span class="meta name">{props.name}</span><span class="grow" />
          <a class="pill" href={props.url} download={props.name}>Download</a>
          <button class="pill" onClick={() => app.closeOverlay()}>Close</button>
        </div>
      </div>
    </div>
  );
}

export function Overlays(props: { app: App }) {
  const o = props.app.overlay;
  if (!o) return null;
  switch (o.kind) {
    case "prompt": return <Prompt key={o.title} overlay={o} />;
    case "menu": return <Menu overlay={o} />;
    case "topic-settings": return <TopicSettings topicId={o.topicId} />;
    case "model-effort": return <ModelEffort convId={o.convId} />;
    case "topic-log": return <TopicLog topicId={o.topicId} />;
    case "instructions": return <Instructions topicId={o.topicId} />;
    case "settings": return <Settings />;
    case "not-sent": return <NotSent />;
    case "image": return <ImageViewer name={o.name} url={o.url} />;
    default: return null;
  }
}
