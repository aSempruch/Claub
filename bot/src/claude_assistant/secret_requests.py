"""Secrets an agent's tool asks the user for: a password typed into a browser field, sudo's password.

The value goes from the user's app straight to the tool that asked and is never a message, never stored, never
logged and never shown to the agent (Alan, 2026-12-06: he kept pasting passwords into chat or files).

A tool asks with ``POST /secret/{conversation}`` on the embedded server (loopback, forwarded to a machine's
processes like the harness servers), ``Authorization: Bearer <CLAUB_SECRET_TOKEN>``, the process's harness token
(``HarnessAuth.token``) of the conversation's agent, so only that conversation's process can ask in it. The body is
``{"label", "reason", "timeout_s"}``; the call waits (default 4 hours, up to 24; the turn's watchdogs pause meanwhile) until the user answers and returns ``{"status": "provided",
"value": …}``, or ``{"status": "skipped" | "expired" | "cancelled" | "unavailable", "message": …}``. Every process
gets the address and token as ``CLAUB_SECRET_URL`` and ``CLAUB_SECRET_TOKEN`` (``secret_env``); without
the app a request is answered "unavailable".

A label ``saved:<login>`` never reaches this module: the endpoint answers it from the agent's saved logins (``passwords``).

The request is a ``secret`` notice in the conversation (protocol 2.18, ``SecretRequest``), pushed as needing the
user; the apps show a masked input with Save and Skip and answer with ``POST /app/v2/secrets/{id}``. The notice
keeps only the label, the reason and the state. The value arrives sealed (protocol 2.54, ``secret_sealing``): the
app encrypts it to the request's one-time key, and one that comes in the clear is refused. A request that is still pending when Claub starts is cancelled
(its caller died with the old process).
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets as _random
import time
from collections.abc import Callable
from dataclasses import dataclass

from claude_assistant.secret_sealing import RequestKey, SealError, SecretIdentity
from claude_assistant.store import Store
from claude_assistant.store.messages import Message

log = logging.getLogger(__name__)

LABEL_MAX = 80
REASON_MAX = 500
VALUE_MAX = 4096
# How long a request waits for the user: hours, since he is often away (Alan, 2026-12-06: he would always miss
# three minutes). While one waits, its conversation's turn is not taken for stuck (``waiting``).
DEFAULT_TIMEOUT_S = 4 * 3600.0
MIN_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 24 * 3600.0
# Pending requests one conversation may hold at once.
PENDING_MAX = 5

PENDING, PROVIDED, SKIPPED, EXPIRED, CANCELLED = "pending", "provided", "skipped", "expired", "cancelled"


# Conversations with a request waiting for the user, and how many: the turn watchdogs (``claude_process``) pause
# for them, since the tool call that asked is silent until the user answers.
_WAITING: dict[str, int] = {}


def waiting(conversation_id: str | None) -> bool:
    """Whether a secret request of *conversation_id* waits for the user now."""
    return bool(conversation_id) and _WAITING.get(conversation_id, 0) > 0


class SecretError(Exception):
    """A request or an answer that cannot be taken: *code* is the wire error, *state* the request's (409)."""

    def __init__(self, status: int, code: str, message: str, state: str | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.state = status, code, message, state


@dataclass
class _Waiting:
    message_id: int
    conversation_id: str
    future: asyncio.Future[str | None]
    key: RequestKey


def one_line(text: str, limit: int) -> str:
    """*text* on one line, cut to *limit* characters."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def secret_env(port: int, conversation: str, token: str) -> dict[str, str]:
    """What a process of *conversation* is given to ask for secrets: the endpoint at its harness *port* (a remote
    process's forwarded one) and its harness token."""
    return {"CLAUB_SECRET_URL": f"http://127.0.0.1:{port}/secret/{conversation}", "CLAUB_SECRET_TOKEN": token}


class SecretRequests:
    """The pending requests of an app-enabled instance (``ClaubCore.secrets``).

    *show* stores a ``secret`` notice in an app conversation and pushes it (``AppConnector.show_secret``), returning
    None when the conversation is not the app's.
    """

    def __init__(self, store: Store, show: Callable[[str, str, str], Message | None], identity: SecretIdentity,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self._show = show
        self._identity = identity
        self._clock = clock
        self._waiting: dict[str, _Waiting] = {}

    def cancel_stale(self) -> int:
        """At start: every request still pending is cancelled, since whoever asked is gone."""
        n = 0
        for message in self.store.messages.pending_secrets():
            if self._close(message.id, CANCELLED) is not None:
                n += 1
        return n

    async def ask(self, conversation_id: str, label: str, reason: str = "",
                  timeout_s: float | None = None) -> dict:
        """Show a request in *conversation_id* and wait for the user's answer: the caller's response body."""
        label = one_line(label, LABEL_MAX)
        if not label:
            raise SecretError(400, "bad_request", "label is required")
        reason = " ".join(str(reason or "").split())[:REASON_MAX]
        timeout = DEFAULT_TIMEOUT_S if timeout_s is None else min(max(float(timeout_s), MIN_TIMEOUT_S), MAX_TIMEOUT_S)
        if sum(1 for w in self._waiting.values() if w.conversation_id == conversation_id) >= PENDING_MAX:
            raise SecretError(429, "too_many", f"at most {PENDING_MAX} requests may wait in one conversation")
        request_id = "sec_" + _random.token_urlsafe(9)
        key = self._identity.for_request(request_id, label, reason)
        request = {"id": request_id, "label": label, "reason": reason, "state": PENDING,
                   "expires_at": self._clock() + timeout, "seal": key.seal}
        message = self._show(conversation_id, json.dumps(request), label)
        if message is None:
            return {"status": "unavailable",
                    "message": "this conversation is not in the Claub app, so there is nowhere to ask the user"}
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = _Waiting(message.id, conversation_id, future, key)
        _WAITING[conversation_id] = _WAITING.get(conversation_id, 0) + 1
        log.info("Secret request %s in %s: %r", request_id, conversation_id, label)
        try:
            value = await asyncio.wait_for(asyncio.shield(future), timeout)
        except TimeoutError:
            self._close(message.id, EXPIRED)
            return {"status": EXPIRED, "message": f"the user did not answer within {int(timeout)} s"}
        except asyncio.CancelledError:
            self._close(message.id, CANCELLED)
            raise
        finally:
            self._waiting.pop(request_id, None)
            if _WAITING.get(conversation_id, 0) <= 1:
                _WAITING.pop(conversation_id, None)
            else:
                _WAITING[conversation_id] -= 1
        if value is None:
            return {"status": SKIPPED, "message": "the user skipped this request"}
        return {"status": PROVIDED, "value": value}

    def answer(self, request_id: str, sealed: object) -> dict:
        """The user's answer, a ``SealedSecret`` (None skips): the request as it is now. ``SecretError`` 404 / 409 /
        400, the last also for a value that was not sealed for this request."""
        waiting = self._waiting.get(request_id)
        if waiting is None:
            state = self._stored_state(request_id)
            if state is None:
                raise SecretError(404, "not_found", "no such secret request")
            # Pending in the store but nobody waits here: its caller is gone.
            raise SecretError(409, "secret_closed", "this request is no longer waiting for an answer",
                              CANCELLED if state == PENDING else state)
        value = None
        if sealed is not None:
            try:
                value = waiting.key.open(sealed)
            except SealError as exc:
                raise SecretError(400, "bad_request", str(exc)) from None
            if not value or len(value) > VALUE_MAX:
                raise SecretError(400, "bad_request", f"the value must be 1 to {VALUE_MAX} characters")
        message = self._close(waiting.message_id, PROVIDED if value is not None else SKIPPED)
        if message is None:
            raise SecretError(409, "secret_closed", "this request is no longer waiting for an answer",
                              self._stored_state(request_id))
        if not waiting.future.done():
            waiting.future.set_result(value)
        log.info("Secret request %s %s", request_id, "provided" if value is not None else "skipped")
        return json.loads(message.secret or "{}")

    def _close(self, message_id: int, state: str) -> Message | None:
        """Set a pending request's *state*; None when it was no longer pending."""
        message = self.store.messages.get(message_id)
        if message is None or message.secret is None:
            return None
        request = json.loads(message.secret)
        request["state"] = state
        request.pop("seal", None)  # its key is gone: nothing can be sealed to it any more
        return self.store.messages.set_secret(message_id, json.dumps(request))

    def _stored_state(self, request_id: str) -> str | None:
        return self.store.messages.secret_state(request_id)
