// Strip of links pinned to a conversation (protocol 2.13), drawn under its header.
import type { Conversation } from "@protocol";
import { linkWhere, pinnedLinks, withoutLink } from "../model/pinned.ts";
import type { App } from "./app.ts";
import { Pin } from "./icons.tsx";

/** The links its agent pinned (2.13) under the title: each opens in a new tab; × unpins it. */
export function PinnedLinks(props: { app: App; conv: Conversation }) {
  const { app, conv } = props;
  const links = pinnedLinks(conv);
  if (links.length === 0) return null;
  const unpin = (url: string) => app.run(() => app.requests.patchConversation(conv.id, { pinned_links: withoutLink(links, url) }));
  return (
    <nav class="pinnedlinks" aria-label="Pinned links">
      {links.map((l) => (
        <span key={l.url} class="pinlink">
          <a href={l.url} target="_blank" rel="noopener noreferrer" title={`${l.title} · ${linkWhere(l.url, location.origin)}`}>
            <Pin size={11} /><span class="t">{l.title}</span>
          </a>
          <button class="x" aria-label={`Unpin ${l.title}`} title="Unpin" onClick={() => unpin(l.url)}>×</button>
        </span>
      ))}
    </nav>
  );
}
