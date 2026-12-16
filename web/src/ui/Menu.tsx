// Context menu on wide screens and bottom sheet on narrow screens.
import { useLayoutEffect, useRef } from "preact/hooks";
import { keyDef } from "../keys/keymap.ts";
import type { Overlay } from "./app.ts";
import { useApp } from "./hooks.ts";

export function Menu(props: { overlay: Extract<Overlay, { kind: "menu" }> }) {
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
