"""Push notifications to the phone: FCM HTTP v1, data-only, high priority.

Data-only so the app always gets to decide what to show (a bubble, a nag, a
full-screen call); high priority so Doze does not hold a call back. The
payloads are protocol v2's (``protocol/v2/schema.json``).

Nothing here blocks the event loop: the OAuth refresh runs in a worker thread
and the HTTP call is async with its own timeout. The core also wraps each push
in a ``wait_for``, so a slow FCM costs one reminder's push, never the loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import aiohttp
import google.auth.transport.requests
from google.oauth2 import service_account

log = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
# Under the core's 10 s wait_for, so aiohttp gives up first and cleans up.
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=8)
_REFRESH_TIMEOUT_S = 10

OK = "ok"
UNREGISTERED = "unregistered"
ERROR = "error"

# How long FCM keeps a push for a phone that is offline; a call's is its ring time.
TTL_S = 3600
# Room for a notification's text, in UTF-8 bytes: FCM caps the whole data
# payload at 4 KB, and counts bytes, not characters.
MAX_BODY_BYTES = 1000
# The longest icon a push carries (its SVG path, in bytes); a longer one is left out and the letter drawn instead.
MAX_ICON_BYTES = 1500
# Longest FCM registration token accepted from a device.
MAX_TOKEN_LEN = 4096


def checked_token(token: object) -> str:
    """A device's FCM registration token, stripped; ``ValueError`` when wrong-typed, blank or oversized."""
    if not isinstance(token, str):
        raise ValueError("token has the wrong type")
    cleaned = token.strip()
    if not cleaned or len(cleaned) > MAX_TOKEN_LEN:
        raise ValueError("token must be the device's FCM token")
    return cleaned


# --- Payloads (``MessagePush``, ``ReminderPush``, ``CallPush``, ``CancelPush`` in protocol/v2/schema.json) ---
# Each returns (data, ttl_s). Every data value is a str: FCM rejects any other type with a 400; Web Push gets the
# same keys as a JSON object. They name conversations and topics by their core ids, never by an agent.


def _body(text: str) -> str:
    raw = text.encode()
    if len(raw) <= MAX_BODY_BYTES:
        return text
    ellipsis = "…".encode()
    # Cut on a character boundary: a split sequence is dropped by "ignore".
    return raw[: MAX_BODY_BYTES - len(ellipsis)].decode(errors="ignore") + "…"


@dataclass(frozen=True)
class Where:
    """The conversation a push is about and where it sits in the tree, as a notification shows it."""

    conversation_id: str
    topic_id: str
    title: str  # the conversation's
    topic_title: str
    topic_path: tuple[str, ...]  # titles from the top-level topic down
    topic_colors: tuple[str, ...]  # each of those topics' resolved colour name ("" when none)
    avatar_url: str = ""
    topic_emoji: str = ""  # the topic's own emoji ("" when none), drawn instead of its monogram's letter
    topic_icon: str = ""  # its own icon's SVG path ("" when none or longer than MAX_ICON_BYTES), likewise
    private: bool = False  # a private machine's conversation: nothing of its text goes in the push

    def keys(self) -> dict[str, str]:
        return {
            "conversation_id": self.conversation_id, "topic_id": self.topic_id, "title": self.title,
            "topic_path": " \u203a ".join(self.topic_path), "topic_colors": ",".join(self.topic_colors),
            "topic_title": self.topic_title, "avatar_url": self.avatar_url, "topic_emoji": self.topic_emoji,
            "topic_icon": self.topic_icon if len(self.topic_icon) <= MAX_ICON_BYTES else "",
        }


def message_push(where: Where, *, message_id: str, seq: int, body: str, level: str, unread: int,
                    silent: bool = False) -> tuple[dict[str, str], int]:
    """Everything a per-conversation bubble or a notification shows: where it is, the preview, how many unread."""
    return {
        "type": "message", **where.keys(), "message_id": message_id, "seq": str(seq), "body": _body(body),
        "level": level, "silent": "1" if silent else "0", "unread": str(unread),
    }, TTL_S


def reminder_push(where: Where, *, message_id: str, reminder_id: str, step: str, body: str,
                     one_off: bool) -> tuple[dict[str, str], int]:
    return {
        "type": "reminder", **where.keys(), "message_id": message_id, "reminder_id": reminder_id, "step": step,
        "body": _body(body), "one_off": "1" if one_off else "0",
    }, TTL_S


def call_push(where: Where, *, call_id: str, ring_s: int) -> tuple[dict[str, str], int]:
    """An incoming call: it rings for *ring_s*, which is also how long the push is worth delivering."""
    keys = where.keys()
    return {
        "type": "call", "call_id": call_id, "conversation_id": keys["conversation_id"], "topic_id": keys["topic_id"],
        "topic_title": keys["topic_title"], "topic_path": keys["topic_path"], "topic_colors": keys["topic_colors"],
        "topic_emoji": keys["topic_emoji"], "topic_icon": keys["topic_icon"], "avatar_url": keys["avatar_url"],
        "ring_s": str(int(ring_s)),
    }, int(ring_s)


def cancel_push(*, reminder_id: str | None = None, conversation_id: str | None = None,
                   through: str | None = None, call_id: str | None = None) -> tuple[dict[str, str], int]:
    """Withdraw a reminder, a ringing call, or what was pushed for a conversation up to message *through*
    (read elsewhere)."""
    if sum(x is not None for x in (reminder_id, conversation_id, call_id)) != 1 or (
            conversation_id is not None and through is None):
        raise ValueError("cancel_push takes a reminder_id, a call_id, or a conversation_id with through")
    if call_id is not None:
        return {"type": "cancel", "call_id": call_id}, TTL_S
    if reminder_id is not None:
        return {"type": "cancel", "reminder_id": reminder_id}, TTL_S
    return {"type": "cancel", "conversation_id": conversation_id, "through": through}, TTL_S


def update_push(*, app_id: str, version_code: int) -> tuple[dict[str, str], int]:
    """A new Android release (2.9; of *app_id* since 2.30): worth delivering for a day, since the app also checks by itself."""
    return {"type": "update", "version_code": str(int(version_code)), "app_id": app_id}, 24 * 3600


class PushSender(Protocol):
    async def send(self, token: str, data: dict[str, str], *, ttl_s: int) -> str:
        """Send one data message. Returns ``"ok"``, ``"unregistered"`` or ``"error"``."""
        ...


class _TimedRequest(google.auth.transport.requests.Request):
    """google-auth's requests transport, with a timeout on the token refresh."""

    def __call__(self, url, method="GET", body=None, headers=None, timeout=_REFRESH_TIMEOUT_S, **kw):
        return super().__call__(url, method, body, headers, timeout, **kw)


def _error_fields(text: str) -> tuple[str, str, bool]:
    """(error.status, error.message, has an UNREGISTERED errorCode) from an FCM error body."""
    try:
        err = json.loads(text).get("error") or {}
        details = err.get("details") or []
        unregistered = any(
            isinstance(d, dict) and d.get("errorCode") == "UNREGISTERED" for d in details
        )
        return str(err.get("status", "")), str(err.get("message", ""))[:200], unregistered
    except (ValueError, AttributeError):
        return "", "", False


class FcmSender:
    """Sends through FCM HTTP v1.

    Construction fails loudly (a missing or unreadable file, or a service
    account without ``project_id``), so a broken push setup stops startup
    instead of silently never ringing the phone.
    """

    def __init__(self, credentials_path: Path, http: aiohttp.ClientSession) -> None:
        self._credentials = service_account.Credentials.from_service_account_file(
            str(credentials_path), scopes=[SCOPE]
        )
        self._project_id = self._credentials.project_id
        if not self._project_id:
            raise ValueError(f"FCM credentials {credentials_path} have no project_id")
        self._http = http
        # One refresh at a time: sends that find the token expired together wait for the first one's.
        self._refreshing = asyncio.Lock()

    async def _access_token(self) -> str:
        if not self._credentials.valid:
            async with self._refreshing:
                if not self._credentials.valid:  # another send may have refreshed it meanwhile
                    # Blocking HTTP inside google-auth, so off the event loop.
                    await asyncio.to_thread(
                        self._credentials.refresh, _TimedRequest()
                    )
        return self._credentials.token

    async def send(self, token: str, data: dict[str, str], *, ttl_s: int) -> str:
        body = {
            "message": {
                "token": token,
                "data": data,
                "android": {"priority": "high", "ttl": f"{ttl_s}s"},
            }
        }
        try:
            headers = {"Authorization": f"Bearer {await self._access_token()}"}
            url = _SEND_URL.format(project_id=self._project_id)
            async with self._http.post(
                url, json=body, headers=headers, timeout=_HTTP_TIMEOUT
            ) as resp:
                if 200 <= resp.status < 300:
                    return OK
                status, message, unregistered = _error_fields(await resp.text())
                if unregistered:
                    return UNREGISTERED
                # A bare 404 also means a wrong project_id: never drop a device on it.
                log.warning("FCM send failed: HTTP %s %s %s", resp.status, status, message)
                return ERROR
        except Exception:
            log.warning("FCM send failed", exc_info=True)
            return ERROR


class NoPush:
    """Used when ``CLAUB_FCM_CREDENTIALS`` is unset: nothing is sent."""

    def __init__(self) -> None:
        self._logged = False

    async def send(self, token: str, data: dict[str, str], *, ttl_s: int) -> str:
        if not self._logged:
            self._logged = True
            log.info("Push is off: CLAUB_FCM_CREDENTIALS is not set")
        return ERROR


def build_sender(http: aiohttp.ClientSession) -> PushSender:
    """FCM when ``CLAUB_FCM_CREDENTIALS`` names a service-account file, else NoPush."""
    path = os.environ.get("CLAUB_FCM_CREDENTIALS")
    if not path:
        return NoPush()
    return FcmSender(Path(path), http)
