"""What an embedding app's own login may do (``app.access`` ``embed: <name>``, ``Actor.embed``).

Such a device holds its password inside an app of its own, so it gets that embed's conversations and nothing else.
Everything is refused unless it is opened here: ``AppV2.authorize`` answers 403 to it, and only the routes of
``AppV2.routes`` that name one of these checks (and ``/events``, filtered by ``frame``) take it at all. Another
conversation, its attachments and its secret requests are answered as if they did not exist.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import Request

from claude_assistant.app_v2.request import Refusal

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

# The live frames about one conversation, which each name it.
_CONVERSATION_FRAMES = frozenset({"activity", "reply_delta", "turn_status"})
# A deletion names only an id, and its conversation is already gone with it.
_DELETED_KINDS = frozenset({"conversation", "message"})


class EmbedAccess:
    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.store = v2.store

    def owns(self, embed: str, conversation_id: str | None) -> bool:
        return conversation_id is not None and embed in self.store.conversations.links(conversation_id)

    # --- Checks of a route (each raises ``Refusal``) ---

    def listing(self, request: Request, embed: str) -> None:
        """``GET /embeds``: the handler lists the caller's own."""

    def named(self, request: Request, embed: str) -> None:
        name = request.path_params["name"]
        if name != embed:
            raise Refusal(404, "unknown_embed", f"There is no embed {name}.")

    def conversation(self, request: Request, embed: str) -> None:
        conversation_id = request.path_params["id"]
        if not self.owns(embed, conversation_id):
            raise Refusal(404, "unknown_conversation", f"There is no conversation {conversation_id}.")

    def attachment(self, request: Request, embed: str) -> None:
        if not self.owns(embed, self.store.messages.attachment_conversation(request.path_params["id"])):
            raise Refusal(404, "not_found", "There is no such attachment.")

    def secret(self, request: Request, embed: str) -> None:
        if not self.owns(embed, self.store.messages.secret_conversation(request.path_params["id"])):
            raise Refusal(404, "not_found", "There is no such secret request.")

    # --- The live feed ---

    def frame(self, embed: str, frame: dict) -> bool:
        """Whether *frame* (a feed item or a live frame, after ``caught_up``) goes to the embed's socket."""
        kind = frame["type"]
        if kind == "conversation":
            return self.owns(embed, frame["conversation"]["id"])
        if kind == "message":
            return self.owns(embed, frame["message"]["conversation_id"])
        if kind in _CONVERSATION_FRAMES:
            return self.owns(embed, frame["conversation_id"])
        return kind == "deleted" and frame["kind"] in _DELETED_KINDS
