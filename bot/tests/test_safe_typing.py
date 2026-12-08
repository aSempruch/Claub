"""The typing indicator is cosmetic: no failure of it may drop a message."""

import asyncio

import aiohttp
import pytest

from claude_assistant.discord_connector import _safe_typing


class _Typing:
    def __init__(self, enter):
        self._enter = enter

    async def __aenter__(self):
        return await self._enter()

    async def __aexit__(self, *exc):
        return None


class _Channel:
    id = 123

    def __init__(self, enter):
        self._enter = enter

    def typing(self):
        return _Typing(self._enter)


@pytest.mark.asyncio
async def test_connection_error_on_typing_does_not_drop_body():
    async def enter():
        raise aiohttp.ClientConnectionError("boom")

    ran = False
    async with _safe_typing(_Channel(enter)):
        ran = True
    assert ran


@pytest.mark.asyncio
async def test_hung_typing_call_is_bounded():
    async def enter():
        await asyncio.sleep(60)

    ran = False
    async with asyncio.timeout(10):
        async with _safe_typing(_Channel(enter)):
            ran = True
    assert ran
