from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from claude_assistant.discord import voice as discord_voice
from claude_assistant.discord.voice import DiscordVoiceEndpoint, _DiscordFrames


def _voice_channel(members):
    """A voice channel with members of these ids, joined as a fake recv client."""
    client = SimpleNamespace(sinks=[])
    client.listen = client.sinks.append

    async def connect(cls=None):
        return client

    return SimpleNamespace(
        members=[SimpleNamespace(id=member) for member in members],
        connect=connect, send=AsyncMock(),
    )


def _capture_sink(monkeypatch):
    """Patch voice_recv.BasicSink to keep its callback in the returned holder."""
    holder = SimpleNamespace(callback=None)

    class Sink:
        def __init__(self, callback):
            holder.callback = callback

    monkeypatch.setattr(discord_voice.voice_recv, "BasicSink", Sink)
    return holder


def test_endpoint_passes_only_allowed_speakers_audio(monkeypatch) -> None:
    sink = _capture_sink(monkeypatch)
    received: list[bytes] = []
    endpoint = DiscordVoiceEndpoint(_voice_channel(members=[7]), {7})
    asyncio.run(endpoint.connect(received.append))
    sink.callback(SimpleNamespace(id=8), SimpleNamespace(pcm=b"x" * 3840))
    sink.callback(None, SimpleNamespace(pcm=b"x" * 3840))
    sink.callback(SimpleNamespace(id=7), SimpleNamespace(pcm=b""))
    sink.callback(SimpleNamespace(id=7), SimpleNamespace(pcm=b"y" * 3840))
    assert received == [b"y" * 3840]


def test_discord_frames_are_raw_pcm() -> None:
    frames = _DiscordFrames(SimpleNamespace(read=lambda: b"z" * 3840))
    assert frames.read() == b"z" * 3840 and frames.is_opus() is False


def test_present_needs_an_allowed_member() -> None:
    assert DiscordVoiceEndpoint(_voice_channel(members=[7, 9]), {7}).present()
    assert not DiscordVoiceEndpoint(_voice_channel(members=[9]), {7}).present()


def test_activity_posts_silently_without_mentions() -> None:
    channel = _voice_channel(members=[7])
    asyncio.run(DiscordVoiceEndpoint(channel, {7}).post_activity("Read a file"))
    (text,), kwargs = channel.send.await_args
    mentions = kwargs["allowed_mentions"]
    assert text == "Read a file" and kwargs["silent"] is True
    assert not (mentions.everyone or mentions.users or mentions.roles or mentions.replied_user)


def test_a_turns_tool_calls_show_as_one_activity_message_in_the_channels_chat(tmp_path) -> None:
    """The endpoint formats the turn's tool calls Discord's way: subtext, paths relative to the workspace."""
    from claude_assistant.turn_events import ToolUse

    channel = _voice_channel(members=[7])

    async def turn() -> None:
        activity = DiscordVoiceEndpoint(channel, {7}).turn_activity(tmp_path)
        activity.show(ToolUse("Read", {"file_path": f"{tmp_path}/notes.md"}))
        await activity.close()

    asyncio.run(turn())
    (text,), kwargs = channel.send.await_args
    assert text == "-# \N{OPEN BOOK} Read `notes.md`" and kwargs["silent"] is True
