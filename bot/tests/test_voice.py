from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from claude_assistant.turn_events import Narration, TextDelta, ToolUse, TurnResult
from claude_assistant.config import AssistantConfig, resolve_voice_model
from tests.fakes import make_topics
from claude_assistant.speech import SttStream
from claude_assistant.voice import (
    INTERRUPT_GRACE_SECONDS,
    Playback,
    ProcessingSound,
    SILENCE,
    SpeechText,
    StreamingPCMSource,
    Utterance,
    VoiceSession,
    interruption_note,
    prepare_tts_text,
    synthesize_stream,
)


def rendered(seconds: float, complete: bool = True, text: str = "") -> StreamingPCMSource:
    """A source holding ``seconds`` of synthesized 48 kHz stereo audio speaking ``text``."""
    source = StreamingPCMSource()
    source.mark(text)
    source.feed(bytes(int(48000 * seconds) * 4), 48000, 2, 2)
    if complete:
        source.finish()
    return source


def test_voice_module_has_no_discord_dependency() -> None:
    import claude_assistant.voice as voice
    source = Path(voice.__file__).read_text()
    assert "import discord" not in source and "voice_recv" not in source


def test_voice_model_selects_per_topic_with_global_fallback(store, tmp_path):
    make_topics(store, tmp_path, ("main", "other"))
    store.topics.set_setting(store.topics.id_of("main"), "voice", {"model": "opus"}, actor="test")
    config = AssistantConfig(voice_models={"claude": "sonnet"})
    assert resolve_voice_model(config, store.topics.resolve(store.topics.id_of("main"))) == "opus"
    assert resolve_voice_model(config, store.topics.resolve(store.topics.id_of("other"))) == "sonnet"
    assert resolve_voice_model(AssistantConfig(), None) is None


def test_a_conversations_own_voice_model_comes_first(store, tmp_path):
    """conversation's voice model → topic's voice.model → voice_models.claude → None (the chat model's resolution)."""
    make_topics(store, tmp_path, ("main",))
    main = store.topics.id_of("main")
    store.topics.set_setting(main, "voice", {"model": "opus"}, actor="test")
    config = AssistantConfig(voice_models={"claude": "sonnet"})
    settings = store.topics.resolve(main)
    assert resolve_voice_model(config, settings, "haiku") == "haiku"
    assert resolve_voice_model(config, settings, None) == "opus"
    assert resolve_voice_model(config, None, None) == "sonnet"
    assert resolve_voice_model(AssistantConfig(), None, None) is None


def test_voice_process_uses_voice_settings(tmp_path):
    from claude_assistant.claude_process import AgentProcess
    from claude_assistant.process_builder import build_agent_process

    config = AssistantConfig(model="sonnet", compact_pct=50)
    process = build_agent_process(
        name="main", workspace=tmp_path, config=config, mcp_configs=[],
        disallowed_skills=[], model_override=resolve_voice_model(config, None),
        effort_override="medium", hooks_enabled=False, debug=True, default_compaction=True,
    )
    assert isinstance(process, AgentProcess)
    cmd = process._build_command(session_id=None)
    assert "--include-partial-messages" in cmd
    # A resumed session gets the current instructions, not those of its first request.
    assert cmd[cmd.index("--system-prompt-snapshot") + 1] == "off"
    assert process.model == "sonnet"
    assert process.effort == "medium"
    assert process.compact_pct is None


def test_text_process_keeps_configured_compaction(store, tmp_path):
    from claude_assistant.process_builder import build_agent_process

    make_topics(store, tmp_path, ("main", "other"))
    main = store.topics.id_of("main")
    store.topics.set_setting(main, "compact_pct", 30, actor="test")
    config = AssistantConfig(model="sonnet", compact_pct=50)
    kwargs = dict(workspace=tmp_path, config=config, mcp_configs=[], disallowed_skills=[])
    assert build_agent_process(name="main", settings=store.topics.resolve(main), **kwargs).compact_pct == 30
    other = store.topics.resolve(store.topics.id_of("other"))
    assert build_agent_process(name="other", settings=other, **kwargs).compact_pct == 50


def test_debug_voice_path_uses_production_voice_process_settings(tmp_path, monkeypatch):
    from claude_assistant import debug_agent

    config = AssistantConfig(voice_models={"claude": "claude-haiku-4-5"})
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "agents.yaml").touch()
    (config_dir / ".claub-generated").touch()  # a home instance's generated config
    captured = {}
    sentinel = object()

    monkeypatch.setattr(debug_agent, "_resolve_paths", lambda: (tmp_path, config_dir))
    monkeypatch.setattr(debug_agent, "load_config", lambda _: config)
    monkeypatch.setattr(debug_agent, "discover_skills", lambda _: [])

    def fake_build(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr("claude_assistant.process_builder.build_agent_process", fake_build)
    from claude_assistant.store import Store
    bot = Store.open(tmp_path / "data" / "claub.sqlite3")  # the bot's first start made the topics
    make_topics(bot, tmp_path, ("main",))
    bot.close()

    assert debug_agent._build_process("main", voice=True) is sentinel
    assert captured["model_override"] == "claude-haiku-4-5"
    assert captured["effort_override"] == "medium"
    assert captured["hooks_enabled"] is False
    assert captured["debug"] is True
    assert captured["default_compaction"] is True


def test_prepare_tts_text_removes_markdown_and_speech_hostile_notation():
    reply = """## Plan
- Send `payload` from A -> B.
- See [the guide](https://example.com).
```python
print("hello")
```
"""
    assert prepare_tts_text(reply) == (
        "Plan Send payload from A to B. See the guide. "
        "Code example omitted from speech."
    )


def test_streaming_source_plays_audio_as_it_arrives():
    source = StreamingPCMSource()
    assert source.read() == bytes(3840)  # underrun before any audio: silence, not the end
    # Wyoming sends 24 kHz mono in pieces; the resampler state carries across them.
    source.feed(b"\x01\x00" * 1200, 24000, 2, 1)
    assert source.ready.is_set()
    source.feed(b"\x01\x00" * 1200, 24000, 2, 1)
    source.finish()
    frames = []
    while frame := source.read():
        assert len(frame) == 3840
        frames.append(frame)
    assert len(frames) == 5
    assert any(frames[0])
    assert source.duration == pytest.approx(0.1, abs=1e-3)
    with pytest.raises(ValueError, match="changed"):
        source.feed(b"\x01\x00" * 10, 16000, 2, 1)


def test_streaming_source_beeps_while_the_agent_works_between_sentences():
    """A long underrun mid-reply plays the processing sound; new speech ends it."""
    wait = StreamingPCMSource.WAITING_SOUND_FRAMES
    source = StreamingPCMSource(waiting_sound=True)
    source.feed(b"\x01\x00" * 960, 48000, 2, 1)  # one frame of speech
    assert any(source.read())
    gap = [source.read() for _ in range(wait + 5)]
    assert not any(b"".join(gap[:wait - 1]))  # short gaps stay silent
    assert any(b"".join(gap[wait - 1:]))  # then the chime
    source.feed(b"\x00\x00" * 960, 48000, 2, 1)
    assert source.read() == bytes(3840)  # speech resumes at once
    assert not any(b"".join(source.read() for _ in range(wait - 1)))
    source.finish()
    assert source.read() == b""


def test_streaming_source_stays_silent_without_waiting_sound():
    source = StreamingPCMSource()
    assert not any(b"".join(source.read() for _ in range(StreamingPCMSource.WAITING_SOUND_FRAMES * 3)))


def test_playback_end_is_unknown_until_synthesis_completes():
    source = rendered(3.0, complete=False)
    playback = Playback(started=10.0, source=source)
    assert playback.end == float("inf")
    source.finish()
    assert playback.end == pytest.approx(13.0)


def test_playback_position_skips_underruns_while_the_agent_works():
    """Time spent waiting for the next sentence is not reply audio.

    A reply that stalled mid-way (the agent working before its next sentence)
    once looked finished seconds before it was, so talking over it counted as a
    quick answer at the end and neither paused nor stopped it.
    """
    frames = lambda seconds: int(seconds * 50)  # noqa: E731 - 20 ms frames
    source = rendered(1.0, complete=False, text="first")
    playback = Playback(started=0.0, source=source)
    for _ in range(frames(1.0)):
        source.read()
    for _ in range(frames(2.0)):  # underrun: silence or the processing sound
        source.read()
    source.mark("second")
    source.feed(bytes(48000 * 2 * 4), 48000, 2, 2)
    source.finish()
    assert playback.end == pytest.approx(5.0)
    assert playback.heard_seconds(onset=0.5, speech_end=1.0, now=6.0) == pytest.approx(0.5)
    assert playback.heard_seconds(onset=2.0, speech_end=2.5, now=6.0) == pytest.approx(1.0)
    assert playback.heard_seconds(onset=4.0, speech_end=4.5, now=6.0) == pytest.approx(2.0)
    assert playback.unheard_after(2.0) == pytest.approx(1.0)


def test_heard_seconds_depends_on_when_user_spoke():
    playback = Playback(started=100.0, source=rendered(10.0, text="one two three four"))
    assert playback.heard_seconds(onset=104.0, speech_end=106.0, now=108.0) == 4.0
    # Spoke over the start of the reply: heard none of it.
    assert playback.heard_seconds(onset=99.0, speech_end=101.0, now=108.0) == 0.0
    # Finished speaking before it began, so listened until now.
    assert playback.heard_seconds(onset=97.0, speech_end=99.0, now=108.0) == 8.0
    assert playback.heard_seconds(onset=97.0, speech_end=99.0, now=130.0) == 10.0


def test_interruption_note_reports_what_was_heard():
    assert "heard none of it" in interruption_note(None)
    assert "tools" in interruption_note(None)
    playback = Playback(started=0.0, source=rendered(10.0, text=" ".join(f"w{i}" for i in range(20))))
    note = interruption_note(playback, 5.0)
    assert "50%" in note
    assert '"...w2 w3 w4 w5 w6 w7 w8 w9"' in note
    assert "heard none of it" in interruption_note(playback, 0.1)
    assert "stopped before finishing" not in note


def test_interruption_note_while_reply_still_streams():
    source = rendered(2.0, complete=False, text="Let me check that.")
    source.mark("Looking at your calendar now.")
    source.feed(bytes(48000 * 4), 48000, 2, 2)  # 1 s so far
    playback = Playback(started=0.0, source=source)
    # All of the first sentence, then half of the second one's audio so far.
    assert playback.heard_words(2.5) == ("Let me check that. Looking at your calendar now.".split(), 6)
    note = interruption_note(playback, 2.5, cut_short=True)
    assert "about 6 words in" in note
    assert '"...Let me check that. Looking at"' in note
    assert "stopped before finishing the reply" in note


def speak_stream(pieces):
    text = SpeechText()
    return [text.feed(piece) for piece in pieces] + [text.finish()]


def test_speech_text_releases_whole_sentences_as_they_arrive():
    assert speak_stream(["Hello there", ". How", " are you? I am", " fine"]) == [
        "", "Hello there. ", "How are you? ", "", "I am fine ",
    ]


def test_speech_text_never_speaks_the_silence_marker():
    assert speak_stream(["[SIL", "ENCE]"]) == ["", "", ""]
    assert speak_stream(["  [SILENCE] Actually", ", hello. There"]) == ["", "", ""]
    spoken = speak_stream(["Sure. [REPLY] Here", " it is. [SILENCE]"])
    assert "".join(spoken) == "Sure. Here it is. "


def test_speech_text_holds_code_and_links_until_closed():
    assert speak_stream([
        "Run this:\n```py\nx = 1. y\n", "```\nSee [Dr. Smith's page", "](https://a.b/c). Bye",
    ]) == ["Run this: ", "Code example omitted from speech. ", "See Dr. Smith's page. ", "Bye "]


def test_speech_text_applies_line_rules_only_at_line_starts():
    assert speak_stream(["## Plan\n- Book it. #1 priority", " is rest.\n"]) == [
        "Plan Book it. ", "#1 priority is rest. ", "",
    ]


def test_speech_text_stops_at_the_limit():
    text = SpeechText(limit=12)
    assert text.feed("One two three. Four five. ") == "One two thre "
    assert text.feed("More. ") == ""
    assert text.finish() == ""


class FakeProcess:
    workspace = "/tmp/voice-workspace"

    def __init__(self):
        self.messages = []
        self.stopped = False

    async def start(self, session_id=None):
        pass

    async def send_message(self, text, on_event=None):
        self.messages.append(text)
        if "voice channel has ended" in text:
            return TurnResult("Important decision")
        return TurnResult(SILENCE)

    async def interrupt(self):
        return False

    async def stop(self):
        self.stopped = True


class FakeAudio:
    def __init__(self):
        self.disconnected = False
        self.stopped = False
        self.playing = False
        self.listening = True
        self.played = []

    def play(self, source, after=None):
        self.played.append(source)
        self.playing = True

    def is_playing(self):
        return self.playing

    def stop_playing(self):
        self.playing = False

    def stop(self):
        self.stopped = True
        self.listening = False

    async def disconnect(self):
        self.disconnected = True

    def is_connected(self):
        return not self.disconnected


def voice_endpoint(audio):
    """A call the session joins as ``audio``, counting joins and recording activity."""
    endpoint = SimpleNamespace(joins=0, activity=[], present=lambda: True)

    async def connect(on_audio):
        endpoint.joins += 1
        return audio

    async def closed():
        endpoint.closed += 1

    def turn_activity(workspace):
        return SimpleNamespace(show=lambda event: endpoint.activity.append((workspace, event)), close=closed)

    endpoint.connect = connect
    endpoint.closed = 0
    endpoint.turn_activity = turn_activity
    return endpoint


@pytest.mark.asyncio
async def test_voice_silence_and_end_handoff(monkeypatch):
    from claude_assistant import voice

    synthesized = []
    async def fake_synthesize(http, uri, voice_name, texts, source):
        while (text := await texts.get()) is not None:
            synthesized.append(text)
        source.finish()

    monkeypatch.setattr(voice, "synthesize_stream", fake_synthesize)
    process = FakeProcess()
    reports = []
    async def report(name, text):
        reports.append((name, text))
        return "ok"

    session = VoiceSession(
        agent_name="main",
        endpoint=voice_endpoint(FakeAudio()),
       
        process=process,
        speech_url="ws://localhost:10301",
        voice=None,
        report=report,
    )
    await session.start("Listen during my interview")
    await asyncio.sleep(0)
    await session.stop()
    assert synthesized == []
    assert process.stopped
    assert len(process.messages) == 2
    assert "Listen during my interview" in process.messages[0]
    assert "sent directly to text-to-speech" in process.messages[0]
    assert "Never use Markdown" in process.messages[0]
    assert reports == [("main", "[Voice session handoff]\nImportant decision")]
    assert "[SILENCE]" not in process.messages[1]
    # The voice copy used to send its summary through message_text_self as soon
    # as the user said they were wrapping up, leaving the real handoff empty.
    assert "only when the user leaves the voice channel" in process.messages[0]
    assert "never send a summary or handoff with message_text_self" in process.messages[0]
    assert "even if you sent requests during the call" in process.messages[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [SILENCE, "", RuntimeError("voice copy died")])
async def test_voice_end_always_hands_off(summary):
    class NoSummary(FakeProcess):
        async def send_message(self, text, on_event=None):
            if "voice channel has ended" not in text:
                return await super().send_message(text, on_event)
            if isinstance(summary, Exception):
                raise summary
            return TurnResult(summary)

    reports = []
    async def report(name, text):
        reports.append((name, text))
        return "ok"

    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(),
        process=NoSummary(), speech_url="ws://localhost:10301", voice=None, report=report,
    )
    session.audio = FakeAudio()
    await session.stop()
    assert len(reports) == 1
    name, text = reports[0]
    assert name == "main" and text.startswith("[Voice session handoff]\n")
    assert "no summary" in text.lower()


@pytest.mark.asyncio
async def test_voice_audio_flushes_one_utterance():
    # Only allowed speakers' audio reaches _on_audio; see test_discord_voice.
    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(),
        process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    session._on_audio(b"\xe8\x03" * 1920)
    await asyncio.sleep(0)
    assert session._pcm
    session._queue_utterance()
    assert session._utterances.qsize() == 0  # under minimum utterance length


@pytest.mark.asyncio
async def test_processing_sound_stops_without_stopping_receiver():
    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(),
        process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    client = FakeAudio()
    client.playing = True
    session.audio = client
    session._processing_sound = True

    session._stop_processing_sound()

    assert not client.playing
    assert client.listening
    assert not client.stopped

    sound = ProcessingSound()
    frames = [sound.read() for _ in range(61)]
    assert all(len(frame) == 3840 for frame in frames)
    assert any(frames[0]) and not any(frames[5])
    assert frames[0] == frames[60]


@pytest.mark.asyncio
async def test_voice_keeps_recording_during_playback():
    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(),
        process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    client = FakeAudio()
    client.playing = True
    session.audio = client
    packet = b"\xe8\x03" * 1920
    for _ in range(20):
        session._accept_audio(packet)
    session._queue_utterance()
    utterance = session._utterances.get_nowait()
    assert utterance.onset <= utterance.end


class PlaybackAudio(FakeAudio):
    """Playback lasts until the test finishes it or the session stops it."""

    def __init__(self):
        super().__init__()
        self.after = None
        self.stop_count = 0
        self.paused = False

    def play(self, source, after=None):
        super().play(source, after)
        self.after = after

    def is_playing(self):
        return self.playing and not self.paused

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def spoken(self):
        return [s for s in self.played if isinstance(s, StreamingPCMSource)]

    def _end(self):
        self.playing = self.paused = False
        after, self.after = self.after, None
        if after:
            after(None)

    def stop_playing(self):
        if self.after:  # a spoken reply, not the processing sound
            self.stop_count += 1
        self._end()

    finish = _end


async def make_barge_in_session(monkeypatch, process, transcripts, duration=10.0):
    from claude_assistant import voice

    transcripts = iter(transcripts)

    async def fake_synthesize(http, uri, voice_name, texts, source):
        # The whole reply renders at once, as soon as its first text arrives.
        if (text := await texts.get()) is not None:
            source.mark(text)
            source.feed(bytes(int(48000 * duration) * 4), 48000, 2, 2)
            while await texts.get() is not None:
                pass
        source.finish()

    monkeypatch.setattr(voice, "synthesize_stream", fake_synthesize)
    session = VoiceSession(
        agent_name="main", endpoint=voice_endpoint(PlaybackAudio()),
        process=process,
        speech_url="", voice=None, report=lambda *_: None,
    )
    real_transcript = session._transcript

    async def fake_transcript(item):
        # Utterances from the live STT stream keep their real transcript.
        return await real_transcript(item) if item.stt is not None else next(transcripts)

    session._transcript = fake_transcript
    await session.start("test")
    # Let the preface turn finish so the test's first input supersedes nothing.
    await wait_for(lambda: session._turn is not None and session._turn.done())
    return session


async def wait_for(condition, timeout=2):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_bot_joins_once_the_opening_can_play(monkeypatch):
    from claude_assistant import voice

    written = asyncio.Event()
    synthesized = asyncio.Event()

    async def fake_synthesize(http, uri, voice_name, texts, source):
        text = await texts.get()
        written.set()
        await synthesized.wait()
        source.mark(text)
        source.feed(bytes(48000 * 4), 48000, 2, 2)
        while await texts.get() is not None:
            pass
        source.finish()

    monkeypatch.setattr(voice, "synthesize_stream", fake_synthesize)

    class GreetingProcess(FakeProcess):
        async def send_message(self, text, on_event=None):
            self.messages.append(text)
            on_event(TextDelta("Hi there. "))
            return TurnResult("Hi there.")

    client = PlaybackAudio()
    endpoint = voice_endpoint(client)
    session = VoiceSession(
        agent_name="main", endpoint=endpoint,
        process=GreetingProcess(), speech_url="", voice=None, report=lambda *_: None,
    )
    starting = asyncio.create_task(session.start("Say hi"))
    await asyncio.wait_for(written.wait(), 2)
    await asyncio.sleep(0.05)
    # The greeting is written, but the call would be silent until it is synthesized.
    assert endpoint.joins == 0
    synthesized.set()
    await asyncio.wait_for(starting, 2)
    assert endpoint.joins == 1
    await wait_for(lambda: client.spoken())
    client.finish()
    await session.stop()


class HeldOpeningProcess(FakeProcess):
    """The opening turn runs until released and says nothing."""

    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()

    async def send_message(self, text, on_event=None):
        if "voice channel has ended" not in text:
            await self.release.wait()
        return await super().send_message(text, on_event)


@pytest.mark.asyncio
async def test_silent_opening_joins_when_its_turn_ends():
    process = HeldOpeningProcess()
    endpoint = voice_endpoint(FakeAudio())
    session = VoiceSession(
        agent_name="main", endpoint=endpoint,
        process=process, speech_url="", voice=None, report=lambda *_: None,
    )
    starting = asyncio.create_task(session.start("Listen in"))
    await asyncio.sleep(0.05)
    assert endpoint.joins == 0
    process.release.set()
    await asyncio.wait_for(starting, 2)
    assert endpoint.joins == 1
    await session.stop()


@pytest.mark.asyncio
async def test_slow_opening_joins_after_the_wait(monkeypatch):
    from claude_assistant import voice

    monkeypatch.setattr(voice, "OPENING_WAIT_SECONDS", 0.05)
    process = HeldOpeningProcess()
    endpoint = voice_endpoint(FakeAudio())
    session = VoiceSession(
        agent_name="main", endpoint=endpoint,
        process=process, speech_url="", voice=None, report=lambda *_: None,
    )
    await asyncio.wait_for(session.start("Look this up first"), 2)
    assert endpoint.joins == 1
    assert not session._turn.done()  # the opening is still being written
    process.release.set()
    await session.stop()


@pytest.mark.asyncio
async def test_failed_join_stops_the_voice_copy():
    process = FakeProcess()

    async def connect(on_audio):
        raise TimeoutError

    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(connect=connect),
        process=process, speech_url="", voice=None, report=lambda *_: None,
    )
    with pytest.raises(TimeoutError):
        await session.start("Say hi")
    assert process.stopped
    assert session._turn.done() and session._worker_task.done()
    assert session._http.closed


class ReplyProcess(FakeProcess):
    def __init__(self):
        super().__init__()
        self.seen = asyncio.Event()

    async def send_message(self, text, on_event=None):
        self.messages.append(text)
        if "The user said: first" in text:
            return TurnResult(" ".join(f"w{i}" for i in range(20)))
        if "The user said: second" in text:
            self.seen.set()
        return TurnResult(SILENCE)


@pytest.mark.asyncio
async def test_talking_over_playback_stops_it_and_reports_heard_part(monkeypatch):
    process = ReplyProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "second"])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    started = session._playback.started
    session._utterances.put_nowait(Utterance(b"second", started + 5, started + 6))
    await asyncio.wait_for(process.seen.wait(), timeout=2)
    assert session.audio.stop_count == 1
    assert process.messages[-1].startswith("[Interrupted: the user talked over")
    assert "50%" in process.messages[-1]
    assert "The user said: second" in process.messages[-1]
    await session.stop()


@pytest.mark.asyncio
async def test_reply_at_end_of_playback_is_not_an_interruption(monkeypatch):
    process = ReplyProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "second"])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    end = session._playback.end
    onset = end - INTERRUPT_GRACE_SECONDS + 0.1
    session._utterances.put_nowait(Utterance(b"second", onset, onset + 1))
    await asyncio.sleep(0.05)
    assert not process.seen.is_set()  # waits for playback to finish
    session.audio.finish()
    await asyncio.wait_for(process.seen.wait(), timeout=2)
    assert session.audio.stop_count == 0
    assert process.messages[-1].startswith("The user said: second")
    await session.stop()


@pytest.mark.asyncio
async def test_speech_during_generation_interrupts_the_turn(monkeypatch):
    class GeneratingProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.generating = asyncio.Event()
            self.release = asyncio.Event()
            self.seen = asyncio.Event()
            self.interrupts = 0

        async def send_message(self, text, on_event=None):
            self.messages.append(text)
            if "The user said: first" in text:
                self.generating.set()
                await self.release.wait()
                return TurnResult("Partial answer that must not be spoken")
            if "The user said: second" in text:
                self.seen.set()
            return TurnResult(SILENCE)

        async def interrupt(self):
            self.interrupts += 1
            self.release.set()
            return True

    process = GeneratingProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "second"])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await asyncio.wait_for(process.generating.wait(), timeout=2)
    assert session._processing_sound
    session._utterances.put_nowait(Utterance(b"second", 1.0, 2.0))
    await asyncio.wait_for(process.seen.wait(), timeout=2)
    assert process.interrupts == 1
    assert session._playback is None
    assert not session.audio.spoken()
    assert process.messages[-1].startswith("[Interrupted: new input arrived before")
    await session.stop()


@pytest.mark.asyncio
async def test_sound_without_words_does_not_interrupt(monkeypatch):
    class GeneratingProcess(ReplyProcess):
        async def interrupt(self):
            raise AssertionError("must not interrupt")

    process = GeneratingProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "..."])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    started = session._playback.started
    session._utterances.put_nowait(Utterance(b"cough", started + 1, started + 1.2))
    await asyncio.sleep(0.05)
    assert session.audio.stop_count == 0
    session.audio.finish()
    await session.stop()


@pytest.mark.asyncio
async def test_voice_chat_uses_speech_queue_and_deletes_attachments(tmp_path):
    chat_seen = asyncio.Event()

    async def fake_transcript(item):
        return "first"

    class ChatProcess(FakeProcess):
        async def send_message(self, text, images=None, on_event=None):
            self.messages.append(text)
            self.images = images
            if "voice channel chat" in text:
                chat_seen.set()
            return TurnResult(SILENCE)

    process = ChatProcess()
    session = VoiceSession(
        agent_name="main", endpoint=voice_endpoint(FakeAudio()),
        process=process,
        speech_url="", voice=None, report=lambda *_: None,
    )
    session._transcript = fake_transcript
    directory = tmp_path / "voice-1"
    directory.mkdir()
    path = directory / "screen.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\nimage")
    await session.start("test")
    session._utterances.put_nowait(Utterance(b"audio", 0.0, 0.0))
    assert session.queue_chat_message(
        f"What is this?\n- {path} (image/png)", directory, [path],
    )
    await asyncio.wait_for(chat_seen.wait(), timeout=2)
    await asyncio.sleep(0)
    assert "The user said: first" in process.messages[1]
    assert "What is this?" in process.messages[2]
    assert f"- {path} (image/png)" in process.messages[2]
    assert process.images == [path]
    assert not directory.exists()
    await session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("recognized", ["", "..."])
async def test_transcript_without_words_does_not_play_processing_sound(recognized):
    transcribed = asyncio.Event()

    async def fake_transcript(item):
        transcribed.set()
        return recognized

    client = FakeAudio()
    session = VoiceSession(
        agent_name="main", endpoint=voice_endpoint(client),
        process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    session._transcript = fake_transcript
    await session.start("test")
    session._utterances.put_nowait(Utterance(b"audio", 0.0, 0.0))
    await asyncio.wait_for(transcribed.wait(), timeout=2)
    await asyncio.sleep(0)
    assert not client.played
    await session.stop()


@pytest.mark.asyncio
async def test_words_while_speaking_pause_playback_until_final_decides(monkeypatch):
    process = ReplyProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "..."])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    started = session._playback.started
    client = session.audio

    session._utterance_id = 5
    session._on_partial(5, started + 3, "")  # no words yet
    assert not client.paused
    session._on_partial(4, started + 3, "stale")  # an older utterance
    assert not client.paused
    session._on_partial(5, started + 3, "hang on")
    assert client.paused and session._held

    # The final transcript has no words after all: carry on where it stopped.
    session._utterances.put_nowait(Utterance(b"x", started + 3, started + 4, id=5))
    await wait_for(lambda: not session._held)
    assert not client.paused
    assert session._playback.started > started  # shifted by the pause
    assert client.stop_count == 0
    client.finish()
    await session.stop()


@pytest.mark.asyncio
async def test_words_during_generation_hold_the_reply_and_beep(monkeypatch):
    class GeneratingProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.generating = asyncio.Event()
            self.release = asyncio.Event()
            self.seen = asyncio.Event()

        async def send_message(self, text, on_event=None):
            self.messages.append(text)
            if "The user said: first" in text:
                self.generating.set()
                await self.release.wait()
                return TurnResult("Reply the user talked over")
            if "The user said: second" in text:
                self.seen.set()
            return TurnResult(SILENCE)

    process = GeneratingProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "second"])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await asyncio.wait_for(process.generating.wait(), timeout=2)
    assert session._processing_sound

    session._utterance_id = 9
    session._on_partial(9, 1.0, "wait")
    assert session._held and not session._processing_sound
    process.release.set()  # generation finishes while the user is still talking
    await asyncio.sleep(0.05)
    assert not session.audio.spoken()  # held, not played

    session._utterances.put_nowait(Utterance(b"second", 1.0, 2.0, id=9))
    await asyncio.wait_for(process.seen.wait(), timeout=2)
    assert not session.audio.spoken()
    assert process.messages[-1].startswith("[Interrupted: new input arrived before")
    await session.stop()


@pytest.mark.asyncio
async def test_words_at_the_end_of_a_reply_do_not_pause_it(monkeypatch):
    process = ReplyProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first"])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    session._utterance_id = 2
    session._on_partial(2, session._playback.end - 1, "thanks")
    assert not session._held and not session.audio.paused
    session.audio.finish()
    await session.stop()


@pytest.mark.asyncio
async def test_too_short_utterance_releases_its_hold(monkeypatch):
    process = ReplyProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first"])
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    session._accept_audio(b"\xe8\x03" * 1920)  # starts utterance, 20 ms long
    session._on_partial(session._utterance_id, session._speech_onset, "a")
    assert session.audio.paused
    session._queue_utterance()  # below the minimum length: dropped
    assert not session._held and not session.audio.paused
    session.audio.finish()
    await session.stop()


async def start_stt_server(handler):
    app = web.Application()
    app.router.add_get("/v1/stt/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/v1/stt/stream"


@pytest.mark.asyncio
async def test_stt_stream_sends_audio_live_and_returns_final():
    received = {"bytes": 0}

    async def handler(request):
        assert request.query["sample_rate"] == "48000" and request.query["channels"] == "2"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                received["bytes"] += len(message.data)
                await ws.send_str(json.dumps({"type": "partial", "text": "hello"}))
            elif json.loads(message.data)["type"] == "stop":
                await ws.send_str(json.dumps({"type": "final", "text": " hello there "}))
                await ws.close()
        return ws

    runner, uri = await start_stt_server(handler)
    partials = []
    try:
        async with aiohttp.ClientSession() as http:
            stream = SttStream(http, uri, partials.append)
            stream.send(bytes(3840))
            stream.send(bytes(3840))
            stream.finish()
            assert await stream.final() == "hello there"
    finally:
        await runner.cleanup()
    assert received["bytes"] == 7680
    assert partials and partials[0] == "hello"


@pytest.mark.asyncio
async def test_stt_stream_error_leaves_the_utterance_without_words():
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_str(json.dumps({"type": "error", "message": "boom"}))
        await ws.close()
        return ws

    runner, uri = await start_stt_server(handler)
    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(),
        process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    try:
        async with aiohttp.ClientSession() as http:
            stream = SttStream(http, uri, lambda text: None)
            stream.finish()
            item = Utterance(b"pcm", 0.0, 0.0, id=1, stt=stream)
            assert await session._transcript(item) == ""
    finally:
        await runner.cleanup()
    assert await session._transcript(Utterance(b"pcm", 0.0, 0.0)) == ""  # no stream at all


@pytest.mark.asyncio
async def test_live_microphone_audio_streams_and_partial_pauses_playback(monkeypatch):
    """End to end: captured packets reach the STT stream; its partial pauses Claub."""
    got_audio = asyncio.Event()

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                if not got_audio.is_set():
                    got_audio.set()
                    await ws.send_str(json.dumps({"type": "partial", "text": "stop"}))
            elif json.loads(message.data)["type"] == "stop":
                await ws.send_str(json.dumps({"type": "final", "text": "stop please"}))
                await ws.close()
        return ws

    runner, uri = await start_stt_server(handler)
    process = ReplyProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first"])
    session.stt_uri = uri
    try:
        session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
        await wait_for(lambda: session._playback is not None)
        for _ in range(20):
            session._accept_audio(b"\xe8\x03" * 1920)
        await asyncio.wait_for(got_audio.wait(), timeout=2)
        await wait_for(lambda: session.audio.paused)
        session._queue_utterance()
        await wait_for(lambda: "The user said: stop please" in process.messages[-1])
        assert process.messages[-1].startswith("[Interrupted: the user talked over")
        assert session.audio.stop_count == 1
        await session.stop()
    finally:
        await runner.cleanup()


async def start_tts_server(handler):
    app = web.Application()
    app.router.add_get("/v1/tts/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/v1/tts/stream"


@pytest.mark.asyncio
async def test_synthesize_stream_plays_marked_sentences_before_the_reply_ends():
    received = []

    async def handler(request):
        received.append(("voice", request.query.get("voice")))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = json.loads(message.data)
            if data["type"] == "text":
                received.append(data["text"])
                await ws.send_str(json.dumps({
                    "type": "sentence", "text": data["text"].strip(), "rate": 24000, "width": 2, "channels": 1,
                }))
                await ws.send_bytes(b"\x01\x00" * 2400)  # 0.1 s
            elif data["type"] == "end":
                await ws.send_str(json.dumps({"type": "done"}))
                await ws.close()
        return ws

    runner, uri = await start_tts_server(handler)
    texts = asyncio.Queue()
    source = StreamingPCMSource()
    try:
        async with aiohttp.ClientSession() as http:
            task = asyncio.create_task(synthesize_stream(http, uri, "bm_george", texts, source))
            texts.put_nowait("First sentence. ")
            await asyncio.wait_for(source.ready.wait(), 2)
            assert not source.complete  # audio arrived while the reply is still open
            texts.put_nowait("Second one. ")
            texts.put_nowait(None)
            await asyncio.wait_for(task, 2)
    finally:
        await runner.cleanup()
    assert received == [("voice", "bm_george"), "First sentence. ", "Second one. "]
    assert source.complete
    assert [(round(start, 3), round(end, 3), text) for start, end, text in source.sentences()] == [
        (0.0, 0.1, "First sentence."), (0.1, 0.2, "Second one."),
    ]
    # All of the first sentence and half of the second.
    assert Playback(0.0, source).heard_words(0.15) == (["First", "sentence.", "Second", "one."], 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, error", [
    ({"type": "error", "message": "boom"}, "boom"),
    (None, "closed before the reply"),
])
async def test_synthesize_stream_fails_on_error_or_early_close(reply, error):
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive()
        if reply:
            await ws.send_str(json.dumps(reply))
        await ws.close()
        return ws

    runner, uri = await start_tts_server(handler)
    texts = asyncio.Queue()
    texts.put_nowait("Hello. ")
    source = StreamingPCMSource()
    try:
        async with aiohttp.ClientSession() as http:
            with pytest.raises(RuntimeError, match=error):
                await asyncio.wait_for(synthesize_stream(http, uri, None, texts, source), 2)
    finally:
        await runner.cleanup()
    assert source.complete and source.ready.is_set()


@pytest.mark.asyncio
async def test_cancelling_speech_closes_the_tts_stream():
    closed = asyncio.Event()

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass
        closed.set()  # the server stops rendering here
        return ws

    runner, uri = await start_tts_server(handler)
    texts = asyncio.Queue()
    texts.put_nowait("Hello. ")
    try:
        async with aiohttp.ClientSession() as http:
            task = asyncio.create_task(synthesize_stream(http, uri, None, texts, StreamingPCMSource()))
            await asyncio.sleep(0.1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.wait_for(closed.wait(), 2)
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_reply_is_spoken_while_generating_and_barge_in_stops_both(monkeypatch):
    from claude_assistant import voice

    class StreamingProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()
            self.seen = asyncio.Event()
            self.interrupts = 0

        async def send_message(self, text, on_event=None):
            self.messages.append(text)
            if "The user said: first" in text:
                on_event(TextDelta("Let me check that. "))
                on_event(TextDelta("Looking"))
                await self.release.wait()  # e.g. a tool call
                return TurnResult("Let me check that. Looking")
            if "The user said: second" in text:
                self.seen.set()
            return TurnResult(SILENCE)

        async def interrupt(self):
            self.interrupts += 1
            self.release.set()
            return True

    process = StreamingProcess()
    session = await make_barge_in_session(monkeypatch, process, ["first", "second"])
    rendered_texts = []

    async def fake_synthesize(http, uri, voice_name, texts, source):
        try:
            while (text := await texts.get()) is not None:
                rendered_texts.append(text)
                source.mark(text)
                source.feed(bytes(48000 * 4 * 2), 48000, 2, 2)  # 2 s per piece
        finally:
            source.finish()

    monkeypatch.setattr(voice, "synthesize_stream", fake_synthesize)
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._playback is not None)
    # Speaking began with the first sentence while generation is still running.
    assert not process.release.is_set()
    assert rendered_texts == ["Let me check that. "]
    assert session._playback.end == float("inf")

    started = session._playback.started
    session._utterances.put_nowait(Utterance(b"second", started + 1.2, started + 2))
    await asyncio.wait_for(process.seen.wait(), timeout=2)
    assert session.audio.stop_count == 1
    assert process.interrupts == 1
    assert rendered_texts == ["Let me check that. "]  # the unfinished rest is dropped
    note = process.messages[-1]
    assert note.startswith("[Interrupted: the user talked over")
    # 1.2 s into a 2 s, four-word sentence: two words heard.
    assert "about 2 words in" in note and '"...Let me"' in note
    assert "stopped before finishing the reply" in note
    await session.stop()


@pytest.mark.asyncio
async def test_voice_turn_hands_its_tool_calls_to_the_endpoint(monkeypatch, tmp_path):
    from claude_assistant import voice

    async def fake_synthesize(http, uri, voice_name, texts, source):
        while await texts.get() is not None:
            pass
        source.finish()

    monkeypatch.setattr(voice, "synthesize_stream", fake_synthesize)

    class ToolProcess(FakeProcess):
        workspace = tmp_path

        async def send_message(self, text, on_event=None):
            on_event(Narration("Checking."))
            on_event(ToolUse("Read", {"file_path": "/w/notes.md"}))
            return TurnResult(SILENCE)

    endpoint = voice_endpoint(FakeAudio())
    session = VoiceSession(
        agent_name="main", endpoint=endpoint,
        process=ToolProcess(), speech_url="ws://localhost:10301", voice=None,
        report=None,
    )
    session.audio = FakeAudio()
    await session._take_turn("The user said: check my notes")
    # Only the tool calls: what the agent writes is spoken. The endpoint formats them and is told the turn ended.
    assert endpoint.activity == [(tmp_path.absolute(), ToolUse("Read", {"file_path": "/w/notes.md"}))]
    assert endpoint.closed == 1


@pytest.mark.asyncio
async def test_a_hung_tts_server_cannot_hold_a_call_turn(monkeypatch):
    """The call's playback (Discord) gets the same idle deadline as the /ask stream: the turn ends."""
    from claude_assistant import speech, voice

    monkeypatch.setattr(speech, "TTS_IDLE_TIMEOUT_S", 0.3)

    class SpeakingProcess(FakeProcess):
        async def send_message(self, text, on_event=None):
            self.messages.append(text)
            if "The user said: first" in text:
                on_event(TextDelta("Hello there. "))
                return TurnResult("Hello there.")
            return TurnResult(SILENCE)

    session = await make_barge_in_session(monkeypatch, SpeakingProcess(), ["first"])
    stopped = asyncio.Event()

    async def hung_synthesize(http, uri, voice_name, texts, source):
        try:
            await asyncio.Event().wait()  # takes the text, never speaks, never closes
        finally:
            stopped.set()

    monkeypatch.setattr(voice, "synthesize_stream", hung_synthesize)
    session._utterances.put_nowait(Utterance(b"first", 0.0, 0.0))
    await wait_for(lambda: session._turn is not None and not session._turn.done())
    await asyncio.wait_for(asyncio.shield(session._turn), 3)
    assert stopped.is_set()
    await session.stop()


def _frame(level: int) -> bytes:
    """20 ms of 48 kHz stereo 16-bit audio at a steady RMS of ``level``."""
    import struct
    return struct.pack("<h", level) * 1920


def test_steady_noise_above_the_fixed_threshold_stops_counting_as_speech():
    from claude_assistant.speech import LOUD_RMS, NoiseGate
    gate = NoiseGate()
    car = 2 * LOUD_RMS  # Bluetooth audio in a car sat above the fixed threshold
    assert gate.loud(_frame(car))  # too little heard yet to know it is noise
    for _ in range(300):
        gate.loud(_frame(car))
    assert not gate.loud(_frame(car))
    assert gate.loud(_frame(6 * LOUD_RMS))  # speech over the noise still counts


def test_a_quiet_line_keeps_the_fixed_threshold():
    from claude_assistant.speech import LOUD_RMS, NoiseGate
    gate = NoiseGate()
    for _ in range(300):
        gate.loud(_frame(20))
    assert gate.loud(_frame(LOUD_RMS)) and not gate.loud(_frame(LOUD_RMS - 10))


@pytest.mark.asyncio
async def test_noise_before_the_words_does_not_count_as_talking_over_the_reply(monkeypatch):
    """A noisy line started the utterance before the reply; the words came after it began."""
    import claude_assistant.voice as voice
    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(), process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    clock = [100.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    session._accept_audio(_frame(5000))  # noise: the utterance starts at 100
    session._last_loud = 100.0
    clock[0] = 110.0
    session._on_partial(session._utterance_id, 100.0, "hello")
    clock[0] = 111.0
    session._on_partial(session._utterance_id, 100.0, "hello there")
    session._pcm.extend(b"\0" * 64000)
    session._queue_utterance()
    utterance = session._utterances.get_nowait()
    assert utterance.onset == 110.0 - voice.STT_PARTIAL_LAG_SECONDS


@pytest.mark.asyncio
async def test_an_utterance_ends_when_its_transcript_stops_changing_in_noise(monkeypatch):
    import claude_assistant.voice as voice
    session = VoiceSession(
        agent_name="main", endpoint=SimpleNamespace(), process=FakeProcess(),
        speech_url="", voice=None, report=lambda *_: None,
    )
    monkeypatch.setattr(voice.asyncio, "sleep", _no_wait_sleep(session))
    now = voice.time.monotonic()
    session._pcm.extend(b"\0" * 64000)
    session._last_loud = now  # noise keeps it loud
    session._changed_at = now - voice.TRANSCRIPT_STALL_SECONDS - 0.1
    session._words_at = now - 5
    await session._flush_loop()
    assert session._utterances.qsize() == 1


def _no_wait_sleep(session):
    real_sleep = asyncio.sleep

    async def sleep(_):
        session._closed = session._closed or not session._last_loud
        await real_sleep(0)
    return sleep


def test_speech_speed_comes_from_the_environment(monkeypatch):
    from claude_assistant.voice import speech_speed
    for raw, expected in [("", None), ("1.2", 1.2), ("1", None), ("3", None), ("fast", None)]:
        monkeypatch.setenv("CLAUB_VOICE_SPEED", raw)
        assert speech_speed() == expected


@pytest.mark.asyncio
async def test_synthesize_stream_asks_for_the_speed(monkeypatch):
    monkeypatch.setenv("CLAUB_VOICE_SPEED", "1.25")
    queries = []

    async def handler(request):
        queries.append(dict(request.query))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = json.loads(message.data)
            if data["type"] == "text":
                await ws.send_str(json.dumps({"type": "sentence", "text": "Hi.", "rate": 24000, "width": 2, "channels": 1}))
                await ws.send_bytes(b"\0" * 4800)
            elif data["type"] == "end":
                await ws.send_str(json.dumps({"type": "done"}))
                await ws.close()
        return ws

    runner, uri = await start_tts_server(handler)
    texts = asyncio.Queue()
    texts.put_nowait("Hi. ")
    texts.put_nowait(None)
    try:
        async with aiohttp.ClientSession() as http:
            await asyncio.wait_for(synthesize_stream(http, uri, "george", texts, StreamingPCMSource()), 2)
    finally:
        await runner.cleanup()
    assert queries == [{"voice": "george", "speed": "1.25"}]
