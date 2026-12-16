"""Discord voice channel audio for a voice session (see voice.VoiceEndpoint)."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import discord
from discord.ext import voice_recv

from claude_assistant.discord.activity import ToolProgress
from claude_assistant.voice import FrameSource


class _DiscordFrames(discord.AudioSource):
    """A frame source as the raw PCM audio source Discord's player reads."""

    def __init__(self, source: FrameSource) -> None:
        self._source = source

    def read(self) -> bytes:
        return self._source.read()

    def is_opus(self) -> bool:
        return False


class DiscordVoiceAudio:
    """A joined Discord voice channel, as a voice session plays and stops it."""

    def __init__(self, client: voice_recv.VoiceRecvClient) -> None:
        self.client = client

    def play(self, source: FrameSource, after: Callable[[Exception | None], None] | None = None) -> None:
        self.client.play(_DiscordFrames(source), after=after)

    def pause(self) -> None:
        self.client.pause()

    def resume(self) -> None:
        self.client.resume()

    def stop_playing(self) -> None:
        self.client.stop_playing()

    def is_playing(self) -> bool:
        return self.client.is_playing()

    def is_connected(self) -> bool:
        return self.client.is_connected()

    def stop(self) -> None:
        self.client.stop()

    async def disconnect(self) -> None:
        await self.client.disconnect(force=True)


class DiscordVoiceEndpoint:
    """A Discord voice channel, where only the allowed users are heard."""

    def __init__(self, channel: discord.VoiceChannel, allowed_user_ids: set[int]) -> None:
        self.channel = channel
        self.allowed_user_ids = allowed_user_ids

    async def connect(self, on_audio: Callable[[bytes], None]) -> DiscordVoiceAudio:
        """Join the channel and pass each allowed speaker's PCM to ``on_audio``.

        ``on_audio`` runs on voice_recv's reader thread.
        """
        client = await self.channel.connect(cls=voice_recv.VoiceRecvClient)

        def receive(user, data: voice_recv.VoiceData) -> None:
            if user is None or user.id not in self.allowed_user_ids or not data.pcm:
                return
            on_audio(data.pcm)

        try:
            client.listen(voice_recv.BasicSink(receive))
        except BaseException:
            await client.disconnect(force=True)
            raise
        return DiscordVoiceAudio(client)

    def turn_activity(self, workspace: Path) -> ToolProgress:
        """One turn's tool calls as an activity message in the voice channel's chat."""
        return ToolProgress(self.post_activity, workspace=workspace)

    async def post_activity(self, text: str) -> Any:
        return await self.channel.send(
            text, allowed_mentions=discord.AllowedMentions.none(), silent=True,
        )

    def present(self) -> bool:
        return any(m.id in self.allowed_user_ids for m in self.channel.members)
