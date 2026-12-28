"""Handing a running phone call to the user's own phone (``phone_calls``), through Twilio's REST API.

The user's phone rings first and they press a key to take the call, so a voicemail or a pocket never does. Only then
is the other side moved (SIP REFER) to the instance's own number, whose incoming call this module puts in the
conference the user waits in, and only both of them in it is a transfer. Until the REFER the voice is still on the
line, so a transfer nobody took costs nothing.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape

import aiohttp

log = logging.getLogger(__name__)

API = "https://api.twilio.com/2010-04-01/Accounts"
# Twilio's own service that answers with the TwiML in its address: what a pressed key leads to.
ECHO = "https://twimlets.com/echo?Twiml="
RING_S = 25
TAKE_WAIT_S = 60  # ringing, the greeting and the key
JOIN_WAIT_S = 20  # from the REFER to both in the conference
POLL_S = 1.0
OVER = ("completed", "busy", "no-answer", "failed", "canceled")


class TransferError(Exception):
    """A transfer that did not happen; its text says why. *moved*: the voice is no longer on the line."""

    def __init__(self, text: str, *, moved: bool = False) -> None:
        super().__init__(text)
        self.moved = moved


class Twilio:
    """The few requests a transfer makes."""

    def __init__(self, account: str, key: str, secret: str) -> None:
        self._base, self._auth = f"{API}/{account}", aiohttp.BasicAuth(key, secret)

    async def request(self, method: str, path: str, **form: str) -> dict:
        """A request's answer; *form* is a GET's query. TransferError when Twilio refuses it."""
        fields = {"params" if method == "GET" else "data": form}
        async with aiohttp.ClientSession(auth=self._auth, timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.request(method, self._base + path, **fields) as r:
                body = await r.json(content_type=None)
                if r.status >= 300:
                    raise TransferError(f"Twilio refused ({r.status}): {(body or {}).get('message')}")
                return body

    async def in_room(self, room: str) -> set[str]:
        """The ids of the calls in conference *room*."""
        found = (await self.request("GET", "/Conferences.json", FriendlyName=room, Status="in-progress"))["conferences"]
        if not found:
            return set()
        people = await self.request("GET", f"/Conferences/{found[0]['sid']}/Participants.json")
        return {p["call_sid"] for p in people["participants"]}

    async def incoming(self, number: str, caller: str) -> set[str]:
        """The ids of *caller*'s open calls to the instance's own *number*."""
        calls = await self.request("GET", "/Calls.json", To=number, From=caller, Status="in-progress")
        return {c["sid"] for c in calls["calls"] if c["direction"] == "inbound"}


def _join(room: str, *, beep: str = "false", say: str = "") -> str:
    said = f"<Say>{escape(say)}</Say>" if say else ""
    return (f'<Response>{said}<Dial><Conference beep="{beep}" waitUrl="" endConferenceOnExit="true" '
            f'maxParticipants="2">{room}</Conference></Dial></Response>')


def _offer(who: str, room: str) -> str:
    """What the user's phone says when it is picked up."""
    action = escape(ECHO + quote(_join(room, say="Connecting you."), safe=""), {'"': "&quot;"})
    ask = f"<Say>Your call with {escape(who)} is on the line. Press 1 to take it.</Say>"
    gather = f'<Gather numDigits="1" timeout="6" method="GET" action="{action}">{ask}</Gather>'
    return f'<Response><Pause length="1"/>{gather * 2}<Say>Okay, not connecting you.</Say></Response>'


async def _poll(check: Callable[[], Awaitable[Any]], seconds: float) -> Any:
    """*check*'s first true value within *seconds*, else None."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not (got := await check()) and loop.time() < end:
        await asyncio.sleep(POLL_S)
    return got or None


async def transfer(twilio: Twilio, *, number: str, owner_number: str, other: str, who: str,
                   refer: Callable[[str], Awaitable[str | None]]) -> None:
    """Connect the called party *other*, on the line now, with the user at *owner_number*. *number* is the instance's
    own; *refer* moves the call to an address and returns the problem. TransferError when it did not happen."""
    room = f"claub-{secrets.token_hex(8)}"
    phone = (await twilio.request("POST", "/Calls.json", To=owner_number, From=number, Timeout=str(RING_S),
                                  Twiml=_offer(who, room)))["sid"]
    connected = moved = False
    try:
        async def taken() -> str | None:
            if phone in await twilio.in_room(room):
                return "taken"
            status = (await twilio.request("GET", f"/Calls/{phone}.json"))["status"]
            return status if status in OVER else None
        if (got := await _poll(taken, TAKE_WAIT_S)) != "taken":
            raise TransferError("their phone was picked up, but nobody pressed 1 to take the call"
                                if got == "completed" else "they did not pick up their phone")

        before = await twilio.incoming(number, other)
        if problem := await refer(f"tel:{number}"):
            raise TransferError(f"the phone company refused to move the call ({problem})")
        moved = True

        async def arrived() -> set[str]:
            return await twilio.incoming(number, other) - before
        if not (new := await _poll(arrived, JOIN_WAIT_S)):
            raise TransferError("the other side was not moved over", moved=True)
        theirs = new.pop()
        await twilio.request("POST", f"/Calls/{theirs}.json", Twiml=_join(room, beep="onEnter"))

        async def both() -> bool:
            return {phone, theirs} <= await twilio.in_room(room)
        if not await _poll(both, JOIN_WAIT_S):
            raise TransferError("the two sides were not connected", moved=True)
        connected = True
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise TransferError(f"Twilio could not be reached ({type(exc).__name__})", moved=moved) from exc
    finally:
        if not connected:
            await _release(twilio, phone)


async def _release(twilio: Twilio, phone: str) -> None:
    """Let the user's phone go after a transfer that did not happen."""
    try:
        await twilio.request("POST", f"/Calls/{phone}.json", Status="completed")
    except Exception as exc:  # noqa: BLE001 (it may be over already; the transfer's own problem is what counts)
        log.info("Could not hang up the user's leg of a transfer: %s", exc)
