// The which-key popup: shows which keys can follow a pending sequence.
import { GROUPS, keyDef, showKey } from "../keys/keymap.ts";
import { useApp } from "./hooks.ts";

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
