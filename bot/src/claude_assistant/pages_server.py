"""FastMCP server for hosted pages: the ``pages`` MCP (``publish_page``, ``page_state``, ``page_action``, and
``pin_link`` / ``unpin_link`` for the links pinned at the top of the calling conversation).

Served at ``/pages/mcp`` on the bot's local MCP port, and only on instances
whose app connector hosts pages (``app.enabled`` with ``app.url``); elsewhere
agents never see these tools. The agent and the calling conversation come
from the headers Claub writes into each process's harness MCP config
(``HarnessAuth.caller``). A page belongs to its agent: any conversation of
that agent, its voice copy included, can read and drive it. The work is
``pages.PageHost``'s; this module turns tool calls into it and its answers
and errors into words for the agent.
"""
from __future__ import annotations

import contextlib
import json
from collections.abc import Container
from typing import Any

import fastmcp
from starlette.requests import Request

from claude_assistant.embedded_mcp import HarnessAuth
from claude_assistant.pages import CDNS, MAX_PAGE_BYTES, MAX_PAGE_FILES, PageError, PageHost
from claude_assistant.store.conversations import MAX_LINK_TITLE, MAX_PINNED_LINKS

TIDY_PINS = """Keep the pinned links few and worth opening: each time you pin or publish, look
at the returned list and unpin, without asking, what the user is unlikely to open again (a finished test
piece, a replaced version, an option not chosen, a merged pull request). Keep the main link of what you are
working on and anything the user asked to have pinned."""

PUBLISH_DESCRIPTION = f"""Publish an HTML page (a slide deck, a report, a small app) at a private link the user opens in a browser tab.

path is a folder with index.html and its files (images, scripts, styles), or one self-contained HTML file;
absolute or relative to the workspace. Put the returned url in your reply. The page is also pinned at the top
of this conversation (titled by its <title>), so the user can always open it from there; unpin_link removes
the pin (the page stays at its link). Publishing the same path again replaces the page, keeps its link and pin,
and reloads every open tab, so update a page rather than publish each version at a new path. The result's
pinned is the conversation's pinned links. {TIDY_PINS}

At most {MAX_PAGE_BYTES // (1024 * 1024)} MB and {MAX_PAGE_FILES} files; HTML must be UTF-8.

In the page, window.claub already exists (Claub adds it; do not include anything):
  claub.state(obj)                      // what you can read with page_state; latest wins
  claub.action(name, fn, description)   // what page_action can run; fn(args) may return a value or a Promise
A deck: claub.action("next", () => {{ deck.next(); }}, "next slide"); and on every slide change
claub.state({{slide: deck.index + 1, of: deck.total, title: currentSlideTitle}}).
Declare claub.action("restore", s => deck.go(s.slide - 1)) to keep your place across republishes and
reloads: after one, the open tab calls it with the last state; without it the page starts over.
Hidden files (a leading dot) and paths denied to you are left out; the result lists them.

The page runs sandboxed: no network beyond its own files and the CDNs {", ".join(CDNS)}
(copying libraries into the folder is better: it then works offline and never drifts), no forms, no
cookies or storage that lasts, no access to the Claub app. Links open in a new tab."""

STATE_DESCRIPTION = """See a page the user has open: who has it open, its state (what the page passed to claub.state) and its actions.

page is its id or link; leave it out for the page the user looked at most recently among yours that are
open (on a call: "what slide am I on?"). viewer.open is false when no tab has it open; state is then the
last one seen."""

ACTION_DESCRIPTION = """Run one of a page's actions (registered with claub.action) in the tab the user is looking at, for example
flip a deck to the next slide. Returns the action's value and the page's state after it. Fails when no tab
has the page open, for an unknown action, or when the page does not answer within 5 s.

name is the action; args is passed to it; page is the page's id or link (default: as for page_state)."""


PIN_DESCRIPTION = f"""Pin a link at the top of this conversation in the Claub app, where the user can open it at any time
without scrolling back for it: something you keep updating or that the user returns to (a preview, a
dashboard, a document, a pull request). Pages you publish are pinned already.

url is an http(s) link; title is its short label (at most {MAX_LINK_TITLE} characters; default: the url's host
and path). Pinning a link that is pinned already changes its title. A conversation keeps at most
{MAX_PINNED_LINKS}; one more unpins the oldest. Returns the conversation's pinned links.

{TIDY_PINS}"""

UNPIN_DESCRIPTION = """Unpin a link from the top of this conversation (url as pinned, or a page's id or link) when the user is
unlikely to open it again. Only the pin goes: the page or site stays at its link, and can be pinned again.
Returns the pinned links left."""


def create_pages_server(host: PageHost, known: Container[str], *, auth: HarnessAuth) -> fastmcp.FastMCP:
    """Serve the page tools over *host* for the agents in *known*."""
    mcp = fastmcp.FastMCP(name="pages")

    async def publish_page(
        path: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        agent, conversation = auth.caller(request, known)
        try:
            published = await host.publish(agent, conversation, path)
            return json.dumps({**published, "pinned": _links(conversation)})
        except PageError as exc:
            return f"Error: {exc}"

    async def page_state(
        page: str | None = None,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        agent, _ = auth.caller(request, known)
        try:
            return json.dumps(host.state(agent, page))
        except PageError as exc:
            return f"Error: {exc}"

    async def page_action(
        name: str,
        args: Any = None,
        page: str | None = None,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        agent, _ = auth.caller(request, known)
        try:
            return json.dumps(await host.act(agent, name, args, page))
        except PageError as exc:
            return f"Error: {exc}"

    def _links(conversation: str) -> list[dict]:
        found = host.store.conversations.get(conversation)
        return [{"url": link["url"], "title": link["title"]} for link in (found.pinned_links if found else ())]

    async def pin_link(
        url: str,
        title: str | None = None,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        _, conversation = auth.caller(request, known)
        try:
            host.store.conversations.pin_link(conversation, url, title)
        except LookupError:
            return "Error: this conversation is not in Claub's store."
        except ValueError as exc:
            return f"Error: {exc}"
        return json.dumps({"pinned": _links(conversation)})

    async def unpin_link(
        url: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        agent, conversation = auth.caller(request, known)
        target = str(url).strip()
        with contextlib.suppress(PageError):
            target = host.link(host.page(agent, target).id)
        try:
            found = host.store.conversations.unpin_link(conversation, target)
        except LookupError:
            return "Error: this conversation is not in Claub's store."
        if not found:
            return f"Error: {url!r} is not pinned here; pinned: {json.dumps(_links(conversation))}"
        return json.dumps({"pinned": _links(conversation)})

    mcp.tool(publish_page, name="publish_page", description=PUBLISH_DESCRIPTION)
    mcp.tool(page_state, name="page_state", description=STATE_DESCRIPTION)
    mcp.tool(page_action, name="page_action", description=ACTION_DESCRIPTION)
    mcp.tool(pin_link, name="pin_link", description=PIN_DESCRIPTION)
    mcp.tool(unpin_link, name="unpin_link", description=UNPIN_DESCRIPTION)
    return mcp
