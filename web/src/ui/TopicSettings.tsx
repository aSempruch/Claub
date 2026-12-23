// Topic settings dialog: inherited and topic-local settings, MCP connections and topic actions.
import { useEffect, useState } from "preact/hooks";
import type { IconMatch, Json, Topic } from "@protocol";
import { modelDefaultEffort, VOICE_EFFORT } from "../model/modelinfo.ts";
import type { App } from "./app.ts";
import { useApp } from "./hooks.ts";
import { Chevron } from "./icons.tsx";
import { EFFORTS, EFFORT_LABELS, EffortChoices, ModelChoices } from "./ModelChoices.tsx";
import { Glyph, IconSvg, NOTIFY_WORDS, PALETTE, PathText, glyphOf, tint } from "./parts.tsx";

const CHOICES: Record<string, string[]> = { notify: ["all", "needs_you", "none"], ceiling: ["quiet", "bubble", "nag", "call"], effort: [...EFFORTS] };
const KNOWN = ["color", "emoji", "notify", "ceiling", "grants", "model", "effort", "voice", "start_dir", "ephemeral", "quiet"];
export const NAMES: Record<string, string> = { color: "Colour", notify: "Notify", ceiling: "Loudest step", model: "Model", effort: "Effort", browser_profile: "Browser profile", heartbeat: "Heartbeat", grants: "Connections", voice: "Voice", skills: "Skills", avatar: "Picture", start_dir: "Starts in", emoji: "Icon", ephemeral: "Ephemeral conversations", quiet: "Quiet conversations" };

/** What the on/off settings do, as their tooltips say. */
const TOGGLES: Record<string, string> = {
  ephemeral: "New conversations here stay out of Recent and are deleted a day after they go quiet, unless kept",
  quiet: "Its conversations' replies don't notify or badge, and they stay out of Recent; they are kept",
};

export function show(value: Json): string {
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

/**
 * The topic's `voice`: the model and effort its conversations' calls run on (2.39), with the same pills as "Model":
 * each click sets that key of the topic's own `voice` (inherited key by key); the dashed pills are what it inherits
 * (`parent`: its parent's, the effort else medium), and a click on one of those or on its own value takes its own out
 * again. The voice name is kept as it is.
 */
function VoiceSetting(props: { own: Json; value: Json; parent: Json; set: (value: Json) => void; localOnly?: boolean }) {
  const obj = (v: Json): Record<string, Json> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, Json>) : {});
  const own = obj(props.own);
  const value = obj(props.value);
  const text = (v: Json | undefined) => (typeof v === "string" ? v : null);
  const inherited = { model: text(obj(props.parent)["model"]), effort: text(obj(props.parent)["effort"]) ?? VOICE_EFFORT };
  const write = (key: "model" | "effort", v: string | null) => {
    const next: Record<string, Json> = { ...own };
    if (v === null || v === own[key] || v === inherited[key]) delete next[key];
    else next[key] = v;
    props.set(Object.keys(next).length ? next : null);
  };
  const model = text(value["model"]);
  return (
    <div class="model-field voice-field">
      <ModelChoices current={model} topic={inherited.model} onPick={(v) => write("model", v)} localOnly={props.localOnly} />
      <input key={`voice:${model ?? ""}`} defaultValue={model ?? ""} aria-label="Voice model" spellcheck={false}
        placeholder="custom voice model id"
        onKeyDown={(e) => {
          if (e.key !== "Enter") return;
          const v = (e.target as HTMLInputElement).value.trim();
          write("model", v ? v : null);
        }} />
      <EffortChoices current={text(value["effort"]) ?? VOICE_EFFORT} topic={inherited.effort} onPick={(v) => write("effort", v)} />
      {text(value["name"]) && <span class="meta">voice {text(value["name"])}</span>}
    </div>
  );
}

/** Text with no ASCII in it is an emoji; anything else is words to look an icon up by. */
const isEmoji = (text: string) => !/^[\x00-\x7f]*$/.test(text);

/**
 * The topic's icon (2.44) or emoji (2.14), in one field: type an emoji and press Enter to use it, or words
 * ("thermometer") to search the Material Design icons and pick one (Enter takes the first). Empty + Enter clears.
 */
function IconField(props: { app: App; topic: Topic }) {
  const { app, topic } = props;
  const [q, setQ] = useState("");
  const [found, setFound] = useState<IconMatch[]>([]);
  const words = q.trim() && !isEmoji(q.trim()) ? q.trim() : "";
  useEffect(() => {
    if (words.length < 2) { setFound([]); return; }
    let live = true;
    const timer = setTimeout(() => { app.requests.icons(words).then((icons) => { if (live) setFound(icons); }, () => {}); }, 180);
    return () => { live = false; clearTimeout(timer); };
  }, [words]);
  const patch = (settings: Record<string, Json>) => app.run(() => app.requests.patchTopic(topic.id, { settings }));
  const pick = (name: string) => { setQ(""); setFound([]); patch({ icon: name }); };
  const own = topic.settings.icon;
  return (
    <div class="iconfield">
      <div class="iconinput">
        <span class="now"><Glyph {...glyphOf(topic)} /></span>
        <input value={q} aria-label="Icon" spellcheck={false} placeholder={typeof own === "string" ? own : "an emoji, or search icons"}
          onInput={(e) => setQ((e.target as HTMLInputElement).value)}
          onKeyDown={(e) => {
            if (e.key !== "Enter") return;
            const v = q.trim();
            if (!v) patch({ emoji: null, icon: null });
            else if (isEmoji(v)) { setQ(""); patch({ emoji: v }); }
            else if (found[0]) pick(found[0].name);
          }} />
      </div>
      {found.length > 0 && (
        <div class="icongrid" role="listbox" aria-label="Icons">
          {found.map((icon) => (
            <button role="option" class={own === icon.name ? "on" : ""} title={icon.name} aria-label={icon.name} onClick={() => pick(icon.name)}>
              <IconSvg path={icon.path} size={20} />
            </button>
          ))}
        </div>
      )}
      {words.length >= 2 && found.length === 0 && <span class="meta">no icon matches</span>}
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
export function TopicSettings(props: { topicId: string }) {
  const app = useApp();
  const t = app.store.topics.get(props.topicId);
  if (!t) return null;
  const set = (key: string, value: Json) => app.run(() => app.requests.patchTopic(t.id, { settings: { [key]: value } }));
  // The icon (2.44) shares the emoji's row: one field takes either.
  const keys = [...new Set([...KNOWN, ...Object.keys(t.resolved), ...Object.keys(t.settings)])].filter((k) => k !== "icon");
  const color = app.tree.color(t);
  const act = (id: string) => () => { app.overlay = null; app.act(id, null, { topicId: t.id }); app.redraw(); };
  return (
    <div class="scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) app.closeOverlay(); }}>
      <div class="dialog settings" role="dialog" aria-label="Topic settings">
        <div class="pickertitle">Topic settings</div>
        <div class="dialoghead"><PathText path={app.tree.path(t.id)} /></div>
        <div class="settingslist">
          {keys.map((key) => {
            const own = key in t.settings || (key === "emoji" && "icon" in t.settings);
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
                    <span class={"choices" + (key === "effort" ? " effort-choices" : "")}>
                      {CHOICES[key].map((c) => <button class={"pill small" + (value === c ? " primary" : "")} aria-pressed={value === c} onClick={() => set(key, c)}>{key === "notify" ? NOTIFY_WORDS[c] : key === "effort" ? (EFFORT_LABELS[c] ?? c) : c}</button>)}
                    </span>
                  ) : key === "ephemeral" || key === "quiet" ? (
                    <span class="choices" title={TOGGLES[key]}>
                      {([true, false] as const).map((on) => <button class={"pill small" + ((value === true) === on ? " primary" : "")} aria-pressed={(value === true) === on} onClick={() => set(key, on)}>{on ? "on" : "off"}</button>)}
                    </span>
                  ) : key === "grants" ? (
                    <Connections grantable={t.grantable} tools={t.tools ?? {}} value={value} set={(v) => set("grants", v)} />
                  ) : key === "model" ? (
                    <div class="model-field">
                      <ModelChoices current={typeof value === "string" ? value : null} onPick={(v) => set("model", v)} localOnly={t.private === true} />
                      <input key={`model:${show(value)}`} defaultValue={typeof value === "string" ? value : ""} aria-label={NAMES[key]} spellcheck={false}
                        placeholder="custom model id"
                        onKeyDown={(e) => {
                          if (e.key !== "Enter") return;
                          const v = (e.target as HTMLInputElement).value.trim();
                          set("model", v ? v : null);
                        }} />
                    </div>
                  ) : key === "voice" ? (
                    <VoiceSetting own={t.settings[key] ?? null} value={value} set={(v) => set("voice", v)} localOnly={t.private === true}
                      parent={app.store.topics.get(t.parent_id ?? "")?.resolved.voice?.value ?? null} />
                  ) : key === "emoji" ? (
                    <IconField app={app} topic={t} />
                  ) : key === "start_dir" ? (
                    <input key={`${key}:${show(value)}`} defaultValue={typeof value === "string" ? value : ""} aria-label={NAMES[key]} spellcheck={false}
                      placeholder="default"
                      onKeyDown={(e) => {
                        if (e.key !== "Enter") return;
                        const v = (e.target as HTMLInputElement).value.trim();
                        set(key, v ? v : null);
                      }} />
                  ) : <span class="readonly" title={editable ? "" : "Shown as it is; set by asking the agent or in Claub's config"}>{show(value)}</span>}
                </div>
                {modelEffort ? <span class="from">model default</span> : <From app={app} topicId={t.id} source={t.resolved[key]?.from ?? (own ? t.id : null)} />}
                {own && editable ? <button class="link" onClick={() => key === "emoji" ? app.run(() => app.requests.patchTopic(t.id, { settings: { emoji: null, icon: null } })) : set(key, null)} aria-label={`Clear ${NAMES[key] ?? key}`}>Clear</button> : <span />}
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
        <div class="dialogfoot"><span class="meta keyhint">Icon (an emoji, or words to search), model, voice model: type and press Enter (empty clears) · Tab moves · Esc closes</span><span class="grow" /><button class="pill" onClick={() => app.closeOverlay()}>Close</button></div>
      </div>
    </div>
  );
}
