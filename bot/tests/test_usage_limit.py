"""A turn the usage limit stopped continues on its own at the reset (``usage_limit``, ``Continuations`` reason ``limit``)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from claude_assistant.features import Schedules, default_features
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.claude_process import AgentProcess
from claude_assistant.config import AssistantConfig
import random

from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.scheduler import JITTER_MAX, Scheduler
from claude_assistant.store import Store
from claude_assistant.turn_events import TurnResult
from claude_assistant.usage_limit import LIMIT_RETRY_S, RESUME_PROMPT, LimitWatch, is_notice, notice_reset, rejected_reset
from tests.fakes import _FakeProcess, make_topics

NY = ZoneInfo("America/New_York")
# Saturday 2026-11-28 17:54 in New York, when the Black Friday conversation hit the limit.
NOW = datetime(2026, 11, 28, 17, 54, tzinfo=NY).timestamp()
SIX_PM = datetime(2026, 11, 28, 18, 0, tzinfo=NY).timestamp()
NOTICE = "You've hit your session limit · resets 6pm (America/New_York)"


def _rejected(resets: float | None = SIX_PM) -> dict:
    info: dict[str, Any] = {"status": "rejected", "rateLimitType": "five_hour"}
    if resets is not None:
        info["resetsAt"] = resets
    return {"type": "rate_limit_event", "rate_limit_info": info}


def _assistant(text: str, **extra: Any) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, **extra}


# --- Detection ---


def test_the_clis_notice_is_recognised_and_its_reset_read() -> None:
    assert is_notice(NOTICE) and is_notice("You’ve hit your weekly limit · resets Dec 2, 5pm (America/New_York)")
    assert is_notice("RESOURCE_EXHAUSTED: quota exceeded")
    assert is_notice("Quota exceeded · resets 6pm (America/New_York)")
    assert not is_notice("Searching for projectors. You've hit your session limit")
    assert notice_reset(NOTICE, NOW) == SIX_PM
    assert notice_reset("You've hit your session limit · resets 6:30pm (America/New_York)", NOW) == SIX_PM + 1800
    # A time already past today is tomorrow's.
    assert notice_reset("You've hit your session limit · resets 5am (America/New_York)", NOW) == \
        datetime(2026, 11, 29, 5, 0, tzinfo=NY).timestamp()
    assert notice_reset("You've hit your weekly limit · resets Dec 2, 5pm (America/New_York)", NOW) == \
        datetime(2026, 12, 2, 17, 0, tzinfo=NY).timestamp()
    assert notice_reset("You've hit your session limit", NOW) is None
    assert notice_reset("Hello", NOW) is None


def test_a_rejected_rate_limit_event_gives_its_reset() -> None:
    assert rejected_reset(_rejected()) == SIX_PM
    assert rejected_reset(_rejected(None)) is None
    assert rejected_reset({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1}}) is False
    assert rejected_reset({"type": "assistant"}) is False
    # Without its own resetsAt, the full window's.
    full = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "unifiedWindows": {
        "five_hour": {"utilization": 1.0, "resetsAt": SIX_PM}, "seven_day": {"utilization": 0.6, "resetsAt": 9e9}}}}
    assert rejected_reset(full) == SIX_PM


@pytest.mark.parametrize(("events", "last", "expected"), [
    # The API-error assistant message (stream-json's ``error``), with the event's reset.
    ([_rejected(), _assistant(NOTICE, error="rate_limit")], NOTICE, (True, SIX_PM)),
    # Only the error: the notice's time.
    ([_assistant(NOTICE, error="rate_limit")], NOTICE, (True, SIX_PM)),
    # Only the rejection, before a synthetic message.
    ([_rejected(), {"type": "assistant", "message": {"model": "<synthetic>", "content": []}}], "", (True, SIX_PM)),
    # Only the notice's text.
    ([], NOTICE, (True, SIX_PM)),
    # Rejected, but overage let the model answer: not stopped.
    ([_rejected(), _assistant("Here are three projectors.")], "Here are three projectors.", (False, None)),
    ([_assistant("Done.")], "Done.", (False, None)),
])
def test_the_watch_says_when_the_limit_stopped_the_turn(events, last, expected) -> None:
    watch = LimitWatch()
    for event in events:
        watch.feed(event)
    assert watch.stopped(last, NOW) == expected


def _proc(workspace: Path, events: list[dict]) -> AgentProcess:
    proc = AgentProcess(workspace=workspace)
    proc._process = MagicMock()
    proc._process.stdout = asyncio.StreamReader()
    proc._process.stdout.feed_data(b"".join(json.dumps(e).encode() + b"\n" for e in events))
    proc._process.stdout.feed_eof()
    return proc


@pytest.mark.asyncio
async def test_the_turns_result_says_it_was_limited(tmp_path: Path) -> None:
    """The stream the Black Friday turn ended with: narration, a tool call, then the limit."""
    tmp_path.mkdir(exist_ok=True)
    events = [
        _assistant("Searching for current options now."),
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "WebSearch", "input": {}}]}},
        _rejected(),
        _assistant(NOTICE, error="rate_limit"),
        {"type": "result", "subtype": "success", "is_error": True, "result": NOTICE},
    ]
    result = await _proc(tmp_path, events)._read_until_result()
    assert result.limited and result.limit_resets == SIX_PM
    ok = await _proc(tmp_path, [_assistant("Hi"), {"type": "result", "result": "Hi"}])._read_until_result()
    assert not ok.limited and ok.limit_resets is None


# --- The store ---


@pytest.fixture
def store(tmp_path: Path):
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    make_topics(store, tmp_path, ("main",), channels={"main": "100"})
    yield store
    store.close()


def _conv(store: Store) -> str:
    return store.conversations.create(store.topics.id_of("main"), "chat").id


def test_a_resuming_one_shot_is_found_by_its_conversation(store: Store) -> None:
    conv, other = _conv(store), _conv(store)
    topic = store.topics.id_of("main")
    s = store.schedules.create(topic, kind="once", cron="1 18 28 11 *", fire_at=SIX_PM + 60, prompt=RESUME_PROMPT,
                               conversation_id=conv, resumes=True)
    store.schedules.create(topic, kind="once", cron="1 18 28 11 *", fire_at=SIX_PM, prompt="x", conversation_id=conv)
    assert s.resumes and [r.id for r in store.schedules.resuming(conv)] == [s.id]
    assert store.schedules.resuming(other) == []
    with pytest.raises(ValueError):
        store.schedules.create(topic, kind="cron", cron="0 9 * * *", prompt="x", conversation_id=conv, resumes=True)


# --- The runtime and the core ---


class _LimitedProcess(_FakeProcess):
    limited = True

    async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
        if _LimitedProcess.limited:
            return TurnResult(NOTICE, limited=True, limit_resets=SIX_PM)
        return TurnResult(f"reply to {content}")


def _build(**kwargs: Any) -> _LimitedProcess:
    process = _LimitedProcess(kwargs.get("model_override"), kwargs.get("cwd"))
    _FakeProcess.made.append(process)
    return process


@pytest.fixture
def core(tmp_path: Path, store: Store):
    _FakeProcess.made = []
    _LimitedProcess.limited = True
    config = AssistantConfig()
    runtime = AgentRuntime(config=config, layout=make_topics(store, tmp_path, ("main",), channels={"main": "100"}),
                           store=store, config_dir=None, mcp_config=None, all_skills=[])
    core = ClaubCore(config=config, runtime=runtime, features=default_features(config))
    core.feature(Schedules).scheduler = Scheduler(ScheduleStore(store), core.scheduled_turns.handle_scheduled, valid_agents={"main"},
                                rng=random.Random(7))
    runtime.on_limited = core.continue_after_limit
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_build):
        yield core
    runtime.archives.close()


@pytest.mark.asyncio
async def test_a_limited_chat_turn_sets_a_resume_schedule_and_says_so(core: ClaubCore, store: Store) -> None:
    conv = _conv(store)
    replies: list[int] = []
    result = await core.runtime.run_turn("main", "find projectors", conv=conv, kind="chat", on_reply=replies.append)
    [s] = store.schedules.resuming(conv)
    assert s.one_shot and s.state == "active" and s.prompt == RESUME_PROMPT
    assert s.topic_id == store.conversations.get(conv).topic_id
    # Armed with the scheduler's lognormal jitter after its planned time.
    assert s.fire_at < s.next_fire_at <= s.fire_at + JITTER_MAX
    assert result.reply.startswith(NOTICE) and "one-shot schedule you can cancel" in result.reply
    assert "continues this turn on its own" in (store.messages.get(replies[-1]).said or "")


@pytest.mark.asyncio
async def test_a_voice_turn_or_heartbeat_does_not_resume(core: ClaubCore, store: Store) -> None:
    for kind in ("voice", "heartbeat", "memory", None):
        conv = _conv(store)
        result = await core.runtime.run_turn("main", "hi", conv=conv, kind=kind)
        assert store.schedules.resuming(conv) == [] and result.reply == NOTICE


@pytest.mark.asyncio
async def test_a_new_message_drops_the_resume_and_a_new_stop_replaces_it(core: ClaubCore, store: Store) -> None:
    conv = _conv(store)
    await core.runtime.run_turn("main", "find projectors", conv=conv, kind="chat")
    first = store.schedules.resuming(conv)
    await core.runtime.run_turn("main", "still there?", conv=conv, kind="chat")
    second = store.schedules.resuming(conv)
    assert len(first) == len(second) == 1 and first[0].id != second[0].id
    assert store.schedules.get(first[0].id) is None
    _LimitedProcess.limited = False
    await core.runtime.run_turn("main", "never mind", conv=conv, kind="chat")
    assert store.schedules.resuming(conv) == []


def test_continue_after_limit_times(core: ClaubCore, store: Store) -> None:
    conv = _conv(store)
    core.continue_after_limit(conv, SIX_PM, now=NOW)
    assert store.schedules.resuming(conv)[0].fire_at == SIX_PM + 60
    core.continue_after_limit(conv, None, now=NOW)
    assert store.schedules.resuming(conv)[0].fire_at == NOW + LIMIT_RETRY_S + 60
    # A reset already past: a minute from now.
    core.continue_after_limit(conv, NOW - 600, now=NOW)
    [s] = store.schedules.resuming(conv)
    assert s.fire_at == NOW + 60 and s.cron == "55 17 28 11 *"


def test_without_schedules_nothing_is_set(core: ClaubCore, store: Store) -> None:
    core.feature(Schedules).scheduler = None
    conv = _conv(store)
    assert core.continue_after_limit(conv, SIX_PM, now=NOW) is None and store.schedules.resuming(conv) == []


@pytest.mark.asyncio
async def test_its_firing_runs_in_the_stopped_conversation(core: ClaubCore, store: Store) -> None:
    from unittest.mock import AsyncMock
    from tests.fakes import FakeConnector, linked
    fake = FakeConnector(("main",))
    fake.store = store
    core.attach(fake)
    conv = linked(store, "main", "fake", "300")
    core.continue_after_limit(conv, SIX_PM, now=NOW)
    [s] = store.schedules.resuming(conv)
    firing = store.firings.start(lane="schedule", topic_id=s.topic_id, schedule_id=s.id, started_at=SIX_PM + 60)
    before = store.conversations.count()
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("Here are three projectors."))
    assert await core.scheduled_turns.handle_scheduled("main", RESUME_PROMPT, firing_id=firing) == "replied"
    kwargs = core.runtime.run_turn.await_args.kwargs
    assert kwargs["conv"] == conv and kwargs["kind"] == "schedule" and kwargs["firing_id"] == firing
    assert store.conversations.count() == before
    assert store.firings.get(firing).conversation_id == conv
    fake.post.assert_awaited_once_with("main", conv, "Here are three projectors.", message_id=None)
