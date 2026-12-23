"""Protocol v2's search route: ``GET /search`` over shown messages and notes."""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, flag, int_param
from claude_assistant import icons
from claude_assistant.app_wire import DEFAULT_TITLE, message_wire_id
from claude_assistant.archive import DEMOTED_KINDS, HIDDEN_KINDS, query_terms

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

# GET /search: hits a page, the notes a first page starts with, and how many matching messages are ranked.
SEARCH_LIMIT, SEARCH_MAX, SEARCH_NOTES, SEARCH_SCAN = 20, 100, 5, 300


class SearchRoutes:
    """``GET /search``, ``GET /icons`` and ``GET /pages/{id}`` handlers."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.store = v2.store

    async def icons(self, request: Request) -> Response:
        """``GET /icons`` (2.44): the Material Design icons matching ``q`` (a name or words of one, ``thermometer``),
        best first, each with its SVG path, for a topic's ``icon`` picker. ``limit`` caps them."""
        q = request.query_params.get("q", "").strip()
        if not q:
            raise Refusal(400, "bad_request", "q is required.")
        return JSONResponse({"icons": icons.search(q, int_param(request, "limit", icons.SEARCH_LIMIT, 1, icons.SEARCH_MAX))})

    async def page(self, request: Request) -> Response:
        """``GET /pages/{id}`` (2.46): a hosted page's title, which the apps show in place of a bare link to it."""
        page = self.store.pages.get(request.path_params["id"])
        if page is None:
            raise Refusal(404, "not_found", "There is no such page.")
        return JSONResponse({"id": page.id, "title": page.title})

    async def search(self, request: Request) -> Response:
        """``GET /search``: shown messages and notes matching ``q``.

        Every term must match; when nothing does, any term. Ranked as the
        memory search ranks: ``topic`` first, then its ancestors, then the
        rest; open topics before closed ones; Claub's own wake-ups below
        conversations with people. ``topic`` alone only ranks: ``subtree=1``
        limits to it and the topics below it, ``subtree=0`` to it alone.
        The first page starts with the matching notes (at most
        ``SEARCH_NOTES``). ``cursor`` is the ``next`` of the page before.
        """
        params = request.query_params
        q = params.get("q", "").strip()
        if not q:
            raise Refusal(400, "bad_request", "q is required.")
        kinds = set((params.get("kinds") or "message,note").split(","))
        if not kinds <= {"message", "note"}:
            raise Refusal(400, "bad_request", "kinds is any of message and note.")
        limit = int_param(request, "limit", SEARCH_LIMIT, 1, SEARCH_MAX)
        try:
            offset = int(params.get("cursor") or 0)
            if offset < 0:
                raise ValueError
        except ValueError:
            raise Refusal(400, "bad_request", "That cursor is not one this server gave.") from None
        allowed = rank = None
        if "topic" in params:
            focus = self.v2.topic_or_404(params["topic"])
            rank = [t.id for t in reversed(self.store.topics.chain(focus.id))]
            if "subtree" in params:
                allowed = self.store.topics.subtree(focus.id) if flag(request, "subtree") else [focus.id]
        conversation_id = None
        if "conversation" in params:
            conversation_id = self.v2.conversation_or_404(params["conversation"]).id
        terms = query_terms(q)
        hits: list[dict] = []
        for any_term in (False, True) if terms else ():
            expression = (" OR " if any_term else " AND ").join('"' + t.replace('"', '""') + '"' for t in terms)
            try:
                hits = self._hits(expression, kinds, allowed, rank or [], conversation_id)
            except sqlite3.OperationalError:  # a query the index cannot parse matches nothing
                hits = []
            if hits or len(terms) == 1:
                break
        page = hits[offset:offset + limit]
        return JSONResponse({"hits": page, "next": str(offset + limit) if len(hits) > offset + limit else None})

    def _hits(self, expression: str, kinds: set[str], allowed: list[str] | None, rank: list[str],
              conversation_id: str | None) -> list[dict]:
        hits: list[dict] = []
        if "note" in kinds and conversation_id is None:
            notes = self.store.notes.search(None, expression, limit=4 * SEARCH_NOTES, rank=rank)
            for n in [n for n in notes if allowed is None or n.topic_id in allowed][:SEARCH_NOTES]:
                hits.append({"kind": "note", "topic_id": n.topic_id, "conversation_id": None, "message_id": None,
                             "title": None, "role": None, "at": None, "path": n.path, "heading": n.heading,
                             "snippet": n.snippet})
        if "message" in kinds:
            found = self.store.messages.search(
                None, expression, scan=SEARCH_SCAN, exclude_origins=HIDDEN_KINDS, demote_origins=DEMOTED_KINDS,
                topic_ids=allowed, rank=rank, shown_only=True, conversation_id=conversation_id)
            conversations = self.store.conversations.get_many(hit.message.conversation_id for hit in found)
            for hit in found:
                m = hit.message
                c = conversations[m.conversation_id]
                topic_id, title = c.topic_id, c.title or DEFAULT_TITLE
                hits.append({"kind": "message", "topic_id": topic_id, "conversation_id": m.conversation_id,
                             "message_id": message_wire_id(m.id), "title": title, "role": m.role, "at": m.at,
                             "path": None, "heading": None, "snippet": hit.snippet})
        return hits
