// Full-window lightbox for viewing and downloading an image attachment.
import { useEffect } from "preact/hooks";
import { useApp } from "./hooks.ts";

/** A picture from a message, as large as the window allows; a click outside it or Esc closes it. */
export function ImageViewer(props: { name: string; url: string }) {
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
