"""Protocol v2's reminder and secret-request routes."""
from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, read_body
from claude_assistant.secret_requests import SecretError

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

# What a client may do to a reminder (``replied`` is the server's own, from a message in its conversation).
REMINDER_ACTIONS = ("done", "snooze", "skip", "seen", "decline")


class ReminderRoutes:
    """``/reminders/*`` and ``/secrets/{id}`` handlers."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire

    async def list(self, request: Request) -> Response:
        """``GET /reminders?state=open|all``: the open and snoozed ones, or also those touched in the last week."""
        reach = self.connector.reach
        state = request.query_params.get("state", "open")
        if state not in ("open", "all"):
            raise Refusal(400, "bad_request", "state is open or all.")
        reminders = reach.open_or_snoozed() if state == "open" else reach.recent(7)
        conversations = self.store.conversations.shown_many(r.conversation_id for r in reminders)
        shown = [r for r in reminders if r.conversation_id in conversations]
        return JSONResponse({"reminders": [self.wire.reminder_json(r) for r in shown]})

    async def action(self, request: Request) -> Response:
        """``POST /reminders/{id}/actions``: done, snooze, skip, seen or decline (``ReachEngine.reminder_action``)."""
        body = await read_body(request)
        action, seconds = body.get("action"), body.get("seconds")
        if action not in REMINDER_ACTIONS:
            raise Refusal(400, "bad_request", f"action is one of {', '.join(REMINDER_ACTIONS)}.")
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0):
            raise Refusal(400, "bad_request", "seconds must be a positive number.")
        try:
            await self.core.reach_engine.reminder_action(request.path_params["id"], action, seconds)
        except KeyError:
            raise Refusal(404, "not_found", "There is no such reminder.") from None
        except ValueError as exc:
            raise Refusal(400, "bad_request", f"{exc}.") from None
        return JSONResponse(self.wire.reminder_json(self.connector.reach.get(request.path_params["id"])))

    async def answer_secret(self, request: Request) -> Response:
        """``POST /secrets/{id}`` (2.18): the user's answer to a pending secret request (``secret_requests``).
        ``sealed`` carries the value, encrypted for this request (2.54); without it the request is skipped. A
        ``value`` in the clear is refused. Nothing of the value is kept or logged here."""
        body = await read_body(request)
        if "value" not in body:
            raise Refusal(400, "bad_request", "value is required (null skips the request).")
        if body["value"] is not None:
            raise Refusal(400, "sealing_required", "This version sends passwords unencrypted. Update or reload the app.")
        secrets = self.core.secrets
        if secrets is None:
            raise Refusal(404, "not_found", "There is no such secret request.")
        try:
            secret = secrets.answer(request.path_params["id"], body.get("sealed"))
        except SecretError as exc:
            raise Refusal(exc.status, exc.code, f"{exc.message[:1].upper()}{exc.message[1:]}.",
                          {"state": exc.state} if exc.state else None) from None
        return JSONResponse({"secret": secret})
