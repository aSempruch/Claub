"""Protocol v2's embed routes (2.40): an embedding app's conversations, one per key of its own (``embeds.py``).

``GET /embeds`` lists the instance's embeds; ``PUT /embeds/{name}/conversations/{key}`` finds or makes the
conversation linked to *key* in the embed's topic; ``POST /embeds/{name}/conversations/{key}/messages`` does the
same and sends a message into it through the ordinary send path, its source ``embed`` (so its turn is ``auto``).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, read_body, want
from claude_assistant.embeds import EMBED_SOURCE

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

# The longest key an embedding app may give an object.
KEY_MAX = 200


class EmbedRoutes:
    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.store = v2.store
        self.embeds = v2.core.runtime.embeds

    async def list(self, request: Request) -> Response:
        """``GET /embeds``: ``EmbedsResponse``; an embedding app's own login sees its own only."""
        own = request.state.actor.embed
        return JSONResponse({"embeds": [e for e in self.embeds.listing() if own in (None, e["name"])]})

    async def put(self, request: Request) -> Response:
        """``PUT /embeds/{name}/conversations/{key}`` (optional ``EmbedConversationRequest``): the linked
        conversation, 201 when made now, else 200."""
        name, key = self._target(request)
        body = await read_body(request) if await request.body() else {}
        conversation_id, made = self._find_or_make(name, key, self._title(body))
        return JSONResponse(self.v2.conversation_json(conversation_id), status_code=201 if made else 200)

    async def send(self, request: Request) -> Response:
        """``POST /embeds/{name}/conversations/{key}/messages`` (``EmbedMessageRequest``): ``EmbedMessageResponse``,
        201, or 200 for a retry of its ``client_id``."""
        name, key = self._target(request)
        body = await read_body(request)
        conversation_id, _ = self._find_or_make(name, key, self._title(body))
        conversation = self.v2.conversation_or_404(conversation_id)
        answer, status = await self.v2.messages.send_into(
            conversation, {k: v for k, v in body.items() if k != "title"}, EMBED_SOURCE, opens=True)
        return JSONResponse({"conversation": self.v2.conversation_json(conversation_id), **answer},
                            status_code=status)

    def _target(self, request: Request) -> tuple[str, str]:
        name, key = request.path_params["name"], request.path_params["key"]
        if self.embeds.get(name) is None:
            raise Refusal(404, "unknown_embed", f"There is no embed {name}.")
        if not key.strip() or len(key) > KEY_MAX:
            raise Refusal(400, "bad_request", f"A key is 1 to {KEY_MAX} characters.")
        return name, key

    @staticmethod
    def _title(body: dict) -> str | None:
        title = want(body, "title", str, optional=True)
        return title.strip() or None if title is not None else None

    def _find_or_make(self, name: str, key: str, title: str | None) -> tuple[str, bool]:
        """(the conversation embed *name* links to *key*, whether it was made now). A new one is in the embed's
        topic, an app conversation like any other, titled *title* (default the key)."""
        existing = self.store.conversations.by_link(name, key)
        if existing is not None:
            return existing.id, False
        topic_id = self.embeds.get(name)["topic"]
        topic = self.store.topics.get(topic_id)
        if topic is None or topic.parent_id is None:
            raise Refusal(503, "unavailable", f"The topic of embed {name} is not on this server.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        agent = self.v2.workspace_of(topic.id)
        # Nothing is awaited from the lookup to the link, so two requests for one new key make one conversation.
        with self.store.transaction():
            conversation_id = self.connector._new_conversation(agent, "chat", title or key, topic_id=topic.id,
                                                               title=title or key)
            self.store.conversations.link(conversation_id, name, key)
        return conversation_id, True
