"""A prepared agent (protocol 2.33): a topic's next conversation's process started before its first words exist."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_assistant.agent_runtime import MAX_PREPARED, PREPARED_TTL_S, AgentRuntime
from claude_assistant.config import AssistantConfig
from claude_assistant.store import Store
from tests.fakes import V2Harness, _fake_build, _FakeProcess, _ticks, make_topics, place, v2_valid


# --- The runtime ---


@pytest.fixture
def runtime(tmp_path: Path, store: Store) -> Iterator[AgentRuntime]:
    _FakeProcess.made = []
    layout = make_topics(store, tmp_path, ("main", "journalist"))
    runtime = AgentRuntime(config=AssistantConfig(max_processes=4), layout=layout, store=store, config_dir=None,
                           mcp_config=None, all_skills=[])
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        yield runtime
    runtime.archives.close()


async def _prepared(runtime: AgentRuntime, agent: str, topic_id: str) -> float | None:
    """Prepare *topic_id* and wait for its process to have started."""
    expires = runtime.prepare(agent, topic_id)
    await asyncio.gather(*runtime._preparing)
    return expires


def _conversations(store: Store) -> int:
    return store.db.one("SELECT count(*) FROM conversations")[0]


@pytest.mark.asyncio
async def test_prepare_starts_a_process_for_the_topic_without_a_conversation(runtime, store) -> None:
    child = store.topics.create_child(store.topics.id_of("main"), "Lights", actor="test")
    store.topics.set_setting(child.id, "model", "sonnet", actor="test")
    feed = store.feed.newest()
    before = time.time()
    expires = await _prepared(runtime, "main", child.id)
    assert expires is not None and before + PREPARED_TTL_S <= expires <= time.time() + PREPARED_TTL_S
    [process] = _FakeProcess.made
    assert process.is_alive and process.prepared == 1  # its model-free session work done too
    conv = runtime._prepared[child.id].conv
    assert process.model is None and runtime.models.effective_model("main", conv) == "sonnet"
    # Nothing stored: no conversation, no feed item, no state.
    assert _conversations(store) == 0 and store.feed.newest() == feed
    assert len(runtime._slots) == 1 and runtime.live()[0].busy is False


@pytest.mark.asyncio
async def test_the_next_conversation_in_the_topic_adopts_it(runtime, store, caplog) -> None:
    topic = store.topics.id_of("main")
    await _prepared(runtime, "main", topic)
    caplog.set_level(logging.INFO, logger="claude_assistant.agent_runtime")
    conv = runtime.claim_prepared("main", topic)
    assert conv is not None and runtime.claim_prepared("main", topic) is None  # taken once
    assert "Prepared agent" in caplog.text and "adopted" in caplog.text
    assert store.conversations.create(topic, "chat", conversation_id=conv).id == conv
    await runtime.run_turn("main", "lights off", conv=conv)
    [process] = _FakeProcess.made
    assert process.starts == [(None, True)] and process.stops == []
    assert runtime._slots[conv].process is process and not runtime._prepared


@pytest.mark.asyncio
async def test_a_turn_arriving_while_it_starts_waits_for_it(runtime, store) -> None:
    topic = store.topics.id_of("main")
    runtime.prepare("main", topic)
    conv = runtime.claim_prepared("main", topic)
    store.conversations.create(topic, "chat", conversation_id=conv)
    await runtime.run_turn("main", "hi", conv=conv)
    assert len(_FakeProcess.made) == 1 and _FakeProcess.made[0].starts == [(None, True)]


@pytest.mark.asyncio
async def test_another_topic_or_agent_does_not_adopt_it(runtime, store) -> None:
    topic = store.topics.id_of("main")
    await _prepared(runtime, "main", topic)
    assert runtime.claim_prepared("main", store.topics.id_of("journalist")) is None
    assert runtime.claim_prepared("journalist", topic) is None
    assert runtime.claim_prepared("main", topic) is not None


@pytest.mark.asyncio
async def test_preparing_a_topic_again_keeps_its_process_and_renews_it(runtime, store) -> None:
    topic = store.topics.id_of("main")
    await _prepared(runtime, "main", topic)
    slot = next(iter(runtime._slots.values()))
    slot.idle_deadline -= 60
    renewed = await _prepared(runtime, "main", topic)
    assert len(_FakeProcess.made) == 1 and renewed is not None
    assert slot.idle_deadline == pytest.approx(time.monotonic() + PREPARED_TTL_S, abs=1)


@pytest.mark.asyncio
async def test_an_unused_one_expires_and_is_stopped(runtime, store, monkeypatch, caplog) -> None:
    topic = store.topics.id_of("main")
    await _prepared(runtime, "main", topic)
    slot = next(iter(runtime._slots.values()))
    slot.idle_deadline = time.monotonic() - 1
    caplog.set_level(logging.INFO, logger="claude_assistant.agent_runtime")
    await runtime._reap_once()
    [process] = _FakeProcess.made
    assert process.stops == [True] and not runtime._slots and not runtime._prepared
    assert "expired" in caplog.text
    assert runtime.claim_prepared("main", topic) is None and _conversations(store) == 0


@pytest.mark.asyncio
async def test_it_never_takes_the_last_free_slot_and_is_evicted_first(runtime, store) -> None:
    main = store.topics.id_of("main")
    older = [place(runtime, f"c_{n}", _FakeProcess()) for n in range(2)]
    for slot in older:
        slot.process.is_alive = True
        slot.last_activity -= 100  # older than the prepared one
    assert await _prepared(runtime, "main", main) is not None
    assert runtime.prepare("journalist", store.topics.id_of("journalist")) is None  # one slot left, kept free
    assert len(runtime._slots) == 3
    room, evicted = runtime._take_slot()
    assert room and evicted is None  # a free slot is still there
    runtime._slots["c_x"] = runtime._slots.pop("c_0")  # fill the pool
    place(runtime, "c_y", _FakeProcess()).process.is_alive = True
    room, evicted = runtime._take_slot()
    await evicted
    assert room and not runtime._prepared and _FakeProcess.made[0].stops == [True]


@pytest.mark.asyncio
async def test_at_most_max_prepared_at_once(tmp_path, store) -> None:
    _FakeProcess.made = []
    labels = tuple(f"a{n}" for n in range(MAX_PREPARED + 1))
    layout = make_topics(store, tmp_path, labels)
    runtime = AgentRuntime(config=AssistantConfig(max_processes=10), layout=layout, store=store, config_dir=None,
                           mcp_config=None, all_skills=[])
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        results = [await _prepared(runtime, label, store.topics.id_of(label)) for label in labels]
    assert results[-1] is None and all(results[:-1]) and len(_FakeProcess.made) == MAX_PREPARED
    runtime.archives.close()


@pytest.mark.asyncio
async def test_a_prepared_process_that_dies_is_dropped_quietly(runtime, store, monkeypatch) -> None:
    await _prepared(runtime, "main", store.topics.id_of("main"))
    _FakeProcess.made[0].is_alive = False
    reported: list = []
    monkeypatch.setattr(asyncio, "sleep", _ticks(1))

    async def on_death(agent: str, conv: str) -> None:
        reported.append(conv)

    await runtime.supervise(on_death)
    assert reported == [] and not runtime._slots and not runtime._prepared


@pytest.mark.asyncio
async def test_a_failed_start_leaves_nothing(runtime, store) -> None:
    async def broken(self, session_id=None, run_hooks=True):
        raise OSError("no claude")

    with patch.object(_FakeProcess, "start", broken):
        await _prepared(runtime, "main", store.topics.id_of("main"))
    assert not runtime._slots and not runtime._prepared


@pytest.mark.asyncio
async def test_stop_all_stops_a_prepared_process(runtime, store) -> None:
    await _prepared(runtime, "main", store.topics.id_of("main"))
    await runtime.stop_all()
    assert _FakeProcess.made[0].stops == [True] and not runtime._prepared


# --- Protocol v2: POST /topics/{id}/prepare ---


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _built(h: V2Harness) -> list[str]:
    """Record the conversation of every process the runtime builds from now on."""
    built: list[str] = []
    factory = h.core.runtime.builder.process_factory

    def counting(agent, conv, **kw):
        built.append(conv)
        return factory(agent, conv, **kw)

    h.core.runtime.builder.process_factory = counting
    return built


def _settle(h: V2Harness) -> None:
    async def started() -> None:
        await asyncio.gather(*h.core.runtime._preparing)
    h.run(started)


def test_the_capability_is_offered(h) -> None:
    assert "prepare" in h.get("/sync").json()["server"]["capabilities"]


def test_prepare_then_create_runs_the_first_turn_on_the_prepared_process(h) -> None:
    built = _built(h)
    seq = h.get("/sync").json()["seq"]
    r = h.post(f"/topics/{h.topic()}/prepare")
    assert r.status_code == 200, r.text
    v2_valid("PrepareResponse", r.json())
    assert r.json()["prepared"] is True and r.json()["expires_at"] > time.time()
    _settle(h)
    assert len(built) == 1
    # Invisible: no conversation anywhere, nothing in the change feed, no push.
    assert h.get("/conversations").json()["conversations"] == []
    assert h.get(f"/changes?after={seq}").json()["items"] == []
    assert h.push.sent == []
    made = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "lights off"})
    assert made.status_code == 201, made.text
    cid = made.json()["conversation"]["id"]
    assert cid == built[0]
    deadline = time.monotonic() + 5
    while h.get(f"/conversations/{cid}").json()["run"] != "idle" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert built == [cid]  # no second start


def test_a_conversation_with_its_own_start_dir_or_model_does_not_adopt_it(h, tmp_path) -> None:
    built = _built(h)
    h.post(f"/topics/{h.topic()}/prepare")
    _settle(h)
    made = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "x",
                                     "start_dir": str(tmp_path)})
    assert made.json()["conversation"]["id"] != built[0]
    made = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "x",
                                     "model_override": "haiku"})
    assert made.json()["conversation"]["id"] != built[0]
    assert h.core.runtime._prepared  # still there for the next plain one


def test_prepare_refuses_what_takes_no_conversation(h) -> None:
    assert h.post("/topics/t_nope/prepare").json()["error"] == "unknown_topic"
    assert h.post(f"/topics/{h.store.topics.root().id}/prepare").status_code == 400
    h.store.topics.close(h.topic("research"), actor="test")
    assert h.post(f"/topics/{h.topic('research')}/prepare").status_code == 409


def test_prepare_when_the_pool_has_no_room_is_a_no_op(h) -> None:
    h.core.runtime.max_processes = 1
    r = h.post(f"/topics/{h.topic()}/prepare")
    assert r.status_code == 200 and r.json() == {"prepared": False, "expires_at": None}
    v2_valid("PrepareResponse", r.json())
