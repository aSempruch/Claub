// Pinned links (2.13): what a conversation's agent pinned at its top (a link it keeps updating, a page it
// published), so the user opens it without scrolling back for it. The user unpins one with PATCH pinned_links.
import type { Conversation, PinnedLink, PinnedLinkInput } from "@protocol";

/** Its pinned links in the order pinned; none from a server before 2.13. */
export function pinnedLinks(c: Conversation | undefined | null): PinnedLink[] {
  return [...(c?.pinned_links ?? [])];
}

/** The PATCH body's list without *url*: the rest, in their order. */
export function withoutLink(links: PinnedLink[], url: string): PinnedLinkInput[] {
  return links.filter((l) => l.url !== url).map((l) => ({ url: l.url, title: l.title }));
}

/** Where a pinned link points, for its tooltip: the host and path of an outside link; "page" for one of
 *  this instance's hosted pages (`/app/pages/<id>`, which opens in Claub's page wrapper). */
export function linkWhere(url: string, origin: string): string {
  try {
    const u = new URL(url);
    if (u.origin === origin && u.pathname.startsWith("/app/pages/")) return "page";
    return u.host + (u.pathname === "/" ? "" : u.pathname);
  } catch {
    return url;
  }
}
