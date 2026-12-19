// A message's attached files, in the thread and among a running turn's steps.
import { useState } from "preact/hooks";
import type { Attachment } from "@protocol";
import type { App } from "./app.ts";

/**
 * A message's files: a picture is a thumbnail that opens large in the page, anything else
 * (or a picture the browser cannot draw) a link to the file.
 */
export function Attachments(props: { app: App; attachments: Attachment[] }) {
  const { app } = props;
  const [broken, setBroken] = useState<ReadonlySet<string>>(new Set());
  return (
    <div class="attachments">
      {props.attachments.map((a) => {
        const url = app.api.url(`/attachments/${a.id}`);
        if (isPicture(a.mime) && !broken.has(a.id)) {
          return (
            <button key={a.id} class="thumb" aria-label={a.name} title={a.name}
              onClick={(e) => { e.stopPropagation(); app.overlay = { kind: "image", name: a.name, url }; app.redraw(); }}>
              <img src={url} alt={a.name} loading="lazy" onError={() => setBroken((b) => new Set(b).add(a.id))} />
            </button>
          );
        }
        return <a key={a.id} href={url} target="_blank" rel="noopener">{a.name}</a>;
      })}
    </div>
  );
}

const isPicture = (mime: string | undefined): boolean => !!mime && mime.startsWith("image/");
