// Links to Claub itself in agent text: a bare one (its text is its own URL) shows the title of what it opens. The
// agent does nothing for it: whatever way it writes the URL, the page names it.

export interface ClaubLink {
  kind: "page" | "conversation" | "topic";
  id: string;
}

/** What *url* opens on this instance (*origin*): a hosted page, a conversation or a topic; null for any other URL. */
export function claubLink(url: string, origin: string): ClaubLink | null {
  let u: URL;
  try {
    u = new URL(url);
  } catch {
    return null;
  }
  if (u.origin !== origin) return null;
  const page = /^\/app\/pages\/([\w-]+)\/?$/.exec(u.pathname);
  if (page) return { kind: "page", id: page[1] };
  const place = u.pathname === "/" ? /^#\/(c|t)\/([\w.-]+)$/.exec(u.hash) : null;
  return place && { kind: place[1] === "c" ? "conversation" : "topic", id: place[2] };
}

/** A title is asked for again after this long (a page may be republished under another), the old one shown meanwhile. */
export const TITLE_TTL_MS = 10 * 60_000;
/** A failed request (offline, a restart) is tried again after this long. */
export const TITLE_RETRY_MS = 15_000;

/**
 * The titles of links, by what they open. `held` knows some at once (the synced topics and conversations); the
 * rest are asked for once each (`load`, null: there is no such thing, so its link stays a URL) and kept.
 */
export class LinkTitles {
  private got = new Map<string, { title: string | null; until: number }>();
  private asking = new Map<string, Promise<void>>();
  constructor(
    private held: (link: ClaubLink) => string | null | undefined,
    private load: (link: ClaubLink) => Promise<string | null>,
    private now: () => number = Date.now,
  ) {}

  /** Its title now, null while none is known. `changed` is called when asking for it brought another. */
  title(link: ClaubLink, changed: () => void): string | null {
    const held = this.held(link);
    if (held) return held;
    const key = `${link.kind}:${link.id}`;
    const have = this.got.get(key);
    const before = have?.title ?? null;
    if (have && have.until > this.now()) return before;
    let asked = this.asking.get(key);
    if (!asked) {
      asked = this.load(link)
        .then((title) => { this.got.set(key, { title, until: this.now() + TITLE_TTL_MS }); },
          () => { this.got.set(key, { title: before, until: this.now() + TITLE_RETRY_MS }); })
        .finally(() => this.asking.delete(key));
      this.asking.set(key, asked);
    }
    void asked.then(() => { if ((this.got.get(key)?.title ?? null) !== before) changed(); });
    return before;
  }
}
