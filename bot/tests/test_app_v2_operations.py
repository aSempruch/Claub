"""Topic and conversation operations through v2 (plan step 4, tasks 14 to 16)."""
from __future__ import annotations

import time
import uuid

import pytest

from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _child(h, parent: str, title: str = "Trips", **extra) -> dict:
    r = h.post("/topics", {"parent_id": parent, "title": title, **extra})
    assert r.status_code == 201, r.text
    v2_valid("Topic", r.json())
    return r.json()


def _idle(h, cid: str) -> dict:
    deadline = time.monotonic() + 10
    while (c := h.get(f"/conversations/{cid}").json())["run"] != "idle":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return c


# --- task 14 ---

def test_create_at_the_top(h) -> None:
    root = h.store.topics.root().id
    r = h.post("/topics", {"parent_id": root, "title": "Garden"})
    assert r.status_code == 201 and r.json()["parent_id"] == root and r.json()["settings"]["grants"] == {}
    assert r.json()["resolved"]["color"]["value"] and (h.store.topics.get(r.json()["id"]).folder)


def test_bad_setting_names_the_key_and_unknown_keys_are_carried_not_written(h) -> None:
    child = _child(h, h.topic())
    r = h.client.patch(f"/app/v2/topics/{child['id']}", headers=h.headers, json={"settings": {"notify": "loud"}})
    assert r.status_code == 400 and r.json()["details"]["key"] == "notify"
    r = h.client.patch(f"/app/v2/topics/{child['id']}", headers=h.headers, json={"settings": {"sparkle": 1}})
    assert r.status_code == 400 and r.json()["details"]["key"] == "sparkle"
    h.store.db.execute("UPDATE topics SET settings=json_set(settings, '$.legacy', 'x') WHERE id=?", (child["id"],))
    patched = h.client.patch(f"/app/v2/topics/{child['id']}", headers=h.headers, json={"settings": {"effort": "low"}})
    assert patched.json()["settings"] == {"effort": "low", "legacy": "x"}


def test_a_topics_start_dir_must_be_a_directory_on_the_server(h, tmp_path) -> None:
    """As POST /conversations checks its start_dir, saving a topic's checks it exists (else every turn would fail)."""
    child = _child(h, h.topic())
    for bad in (str(tmp_path / "nowhere"), "relative/dir"):
        r = h.client.patch(f"/app/v2/topics/{child['id']}", headers=h.headers, json={"settings": {"start_dir": bad}})
        assert r.status_code == 400 and r.json()["details"]["key"] == "start_dir", bad
    r = h.client.patch(f"/app/v2/topics/{child['id']}", headers=h.headers, json={"settings": {"start_dir": str(tmp_path)}})
    assert r.status_code == 200 and r.json()["settings"]["start_dir"] == str(tmp_path)
    r = h.client.patch(f"/app/v2/topics/{child['id']}", headers=h.headers, json={"settings": {"start_dir": None}})
    assert r.status_code == 200 and "start_dir" not in r.json()["settings"]


def test_the_actor_in_the_log_is_the_verified_caller(h) -> None:
    child = _child(h, h.topic())
    phone = {"Cf-Access-Jwt-Assertion": h.keys.token(common_name="e3674c29d2a7f6c48e25b6c1f0b5c3b4.access", sub="")}
    h.client.patch(f"/app/v2/topics/{child['id']}", headers=phone, json={"title": "Renamed"})
    entries = h.get(f"/topics/{child['id']}/log").json()["entries"]
    v2_valid("TopicLogResponse", {"entries": entries})
    assert [(e["action"], e["actor"]) for e in entries[:2]] == [("rename", "pixel-9"), ("create", "alan@web")]


def test_a_repeated_key_returns_the_first_response(h) -> None:
    key = {"Idempotency-Key": str(uuid.uuid4())}
    first = h.post("/topics", {"parent_id": h.topic(), "title": "Once"}, headers=key)
    again = h.post("/topics", {"parent_id": h.topic(), "title": "Once"}, headers=key)
    assert first.status_code == again.status_code == 201 and again.json() == first.json()
    assert sum(1 for t in h.store.topics.all() if t.title == "Once") == 1


def test_two_requests_with_one_key_at_once_run_once(h) -> None:
    """Second review S5: the bodies arrive slowly, so both requests are in the handler at the same time."""
    import asyncio
    import json

    import httpx

    key = {"Idempotency-Key": str(uuid.uuid4()), "Content-Type": "application/json"}
    raw = json.dumps({"parent_id": h.topic(), "title": "Once"}).encode()

    async def slow():
        yield raw[:10]
        await asyncio.sleep(0.2)
        yield raw[10:]

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app.app), base_url="http://t",
                                     headers=h.headers) as c:
            return await asyncio.gather(*[c.post("/app/v2/topics", content=slow(), headers=key) for _ in range(2)])

    a, b = h.run(go)
    assert a.status_code == b.status_code == 201 and a.json()["id"] == b.json()["id"]
    assert sum(1 for t in h.store.topics.all() if t.title == "Once") == 1


def test_a_key_is_kept_a_day_and_then_swept(h) -> None:
    key = {"Idempotency-Key": str(uuid.uuid4())}
    first = h.post("/topics", {"parent_id": h.topic(), "title": "Daily"}, headers=key).json()
    h.store.db.execute("UPDATE idempotency SET at = at - 86401 WHERE key LIKE 'key:%'")
    later = h.post("/topics", {"parent_id": h.topic(), "title": "Daily"}, headers=key).json()
    assert later["id"] != first["id"], "a day later the key is new again"
    h.store.db.execute("UPDATE idempotency SET at = at - 86401 WHERE key LIKE 'key:%'")
    h.run(h.app.v2.sweep_once)
    assert h.store.db.one("SELECT count(*) FROM idempotency WHERE key LIKE 'key:%'")[0] == 0


def test_post_pins_takes_an_idempotency_key(h) -> None:
    key = {"Idempotency-Key": str(uuid.uuid4())}
    assert h.post("/pins", {"kind": "topic", "id": h.topic()}, headers=key).status_code == 200
    assert h.post("/pins", {"kind": "topic", "id": h.topic("research")}, headers=key).json()["pins"]["items"] == \
        [{"kind": "topic", "id": h.topic()}], "the same key: the first answer, nothing pinned again"


# --- task 15 ---

def _move(h, topic: str, parent: str, before: str | None = None):
    return h.post(f"/topics/{topic}/move", {"parent_id": parent, "before_id": before})


def test_move_into_itself_or_below_is_409_cycle_and_reorder_keeps_positions_dense(h) -> None:
    a, b, c = (_child(h, h.topic(), t)["id"] for t in "ABC")
    below = _child(h, a, "Below")["id"]
    assert _move(h, a, below).json()["error"] == "cycle" and _move(h, a, a).status_code == 409
    assert _move(h, c, h.topic(), a).status_code == 200
    kids = h.store.topics.children(h.topic())
    assert [t.title for t in kids] == ["C", "A", "B"] and [t.position for t in kids] == [0, 1, 2]


def test_moving_across_top_level_topics_and_to_the_top(h) -> None:
    child = _child(h, h.topic())["id"]
    r = _move(h, child, h.topic("research"))
    assert r.status_code == 200 and r.json()["topic"]["parent_id"] == h.topic("research")
    up = _move(h, child, h.store.topics.root().id)
    assert up.status_code == 200 and up.json()["topic"]["parent_id"] == h.store.topics.root().id
    assert h.store.topics.get(child).agent in h.core.runtime.labels(), "a topic moved to the top answers to a label"


def test_move_reports_how_many_live_conversations_restart(h) -> None:
    child = _child(h, h.topic())["id"]
    same = _child(h, h.topic(), "Same")["id"]
    other = _child(h, h.topic(), "Other", settings={"browser_profile": "shopping"})["id"]
    sent = h.post("/conversations", {"topic_id": child, "client_id": str(uuid.uuid4()), "text": "hi"}).json()
    _idle(h, sent["conversation"]["id"])
    assert _move(h, child, same).json()["restarts"] == 0
    assert _move(h, child, other).json()["restarts"] == 1, "its browser profile changes"


def test_a_topic_moved_across_top_level_topics_starts_fresh_sessions_below_it(h) -> None:
    """As one conversation moved across (decision 14): every conversation below, live or not, starts over."""
    child = _child(h, h.topic())["id"]
    sub = _child(h, child, "Sub")["id"]
    a = h.post("/conversations", {"topic_id": child, "client_id": str(uuid.uuid4()), "text": "a"}).json()
    b = h.post("/conversations", {"topic_id": sub, "client_id": str(uuid.uuid4()), "text": "b"}).json()
    ids = [a["conversation"]["id"], b["conversation"]["id"]]
    for cid in ids:
        _idle(h, cid)
    h.post(f"/conversations/{ids[1]}/trash")
    generations = {cid: h.core.runtime.clear_count(cid) for cid in ids}
    within = _move(h, child, _child(h, h.topic(), "Same")["id"])
    assert within.status_code == 200 and within.json()["fresh_sessions"] == 0
    assert {cid: h.core.runtime.clear_count(cid) for cid in ids} == generations, "within one top-level: kept"
    across = _move(h, child, h.topic("research"))
    assert across.status_code == 200 and across.json()["fresh_sessions"] == 2, across.text
    assert all(h.core.runtime.clear_count(cid) == generations[cid] + 1 for cid in ids)
    assert across.json()["restarts"] == 1, "the live one restarts"
    up = _move(h, child, h.store.topics.root().id)
    assert up.json()["fresh_sessions"] == 2 and all(h.core.runtime.clear_count(c) == generations[c] + 2 for c in ids)


def test_fold_up_runs_once_per_closed_topic_that_had_conversations_and_is_hidden(h) -> None:
    child = _child(h, h.topic())["id"]
    sub = _child(h, child, "Sub")["id"]
    _child(h, child, "Empty")
    sent = h.post("/conversations", {"topic_id": sub, "client_id": str(uuid.uuid4()), "text": "notes"}).json()
    _idle(h, sent["conversation"]["id"])
    assert len(h.post(f"/topics/{child}/close").json()["closed"]) == 3
    deadline = time.monotonic() + 5
    while not (folds := h.store.db.all("SELECT id, topic_id, hidden FROM conversations WHERE origin='memory'")):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(0.5)
    folds = h.store.db.all("SELECT id, topic_id, hidden FROM conversations WHERE origin='memory'")
    assert [(r["topic_id"], r["hidden"]) for r in folds] == [(h.topic(), 1)], "only Sub had a conversation"
    asked = [m for m in h.store.messages.said_in(folds[0]["id"]) if m.role == "user"]
    assert len(asked) == 1 and '"Sub" was just closed' in asked[0].said
    assert folds[0]["id"] not in {c["id"] for c in h.get("/conversations", params={"scope": "all"}).json()["conversations"]}


def test_a_locked_topic_can_be_renamed_moved_and_closed(h) -> None:
    child = _child(h, h.topic())["id"]
    other = _child(h, h.topic(), "Other")["id"]
    h.client.patch(f"/app/v2/topics/{child}", headers=h.headers, json={"locked": True})
    assert h.client.patch(f"/app/v2/topics/{child}", headers=h.headers, json={"title": "Still"}).status_code == 200
    assert _move(h, child, other).status_code == 200
    assert h.post(f"/topics/{child}/close").json()["closed"] == [child]


def test_a_top_level_topic_closes_and_reopens(h) -> None:
    r = h.post(f"/topics/{h.topic('research')}/close")
    assert r.json()["closed"] == [h.topic("research")] and "research" not in h.core.runtime.labels()
    assert h.post(f"/topics/{h.topic('research')}/reopen").json()["reopened"] == [h.topic("research")]


# --- task 16 ---

def _started(h, topic: str, text: str = "hello") -> str:
    cid = h.post("/conversations", {"topic_id": topic, "client_id": str(uuid.uuid4()), "text": text}
                 ).json()["conversation"]["id"]
    _idle(h, cid)
    return cid


def test_promote_makes_the_topic_and_moves_the_conversation_in_one_transaction(h, monkeypatch) -> None:
    cid = _started(h, h.topic())
    made = h.post(f"/conversations/{cid}/promote", {"title": "Big plan"})
    assert made.status_code == 201
    v2_valid("PromoteResponse", made.json())
    assert made.json()["conversation"]["topic_id"] == made.json()["topic"]["id"]
    other = _started(h, h.topic(), "second")
    topics_before = len(h.store.topics.all())

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(h.store.conversations, "move", broken)
    with pytest.raises(RuntimeError):
        h.post(f"/conversations/{other}/promote", {"title": "Never"})
    assert len(h.store.topics.all()) == topics_before, "a failure leaves neither the topic nor the move"
    assert h.store.conversations.get(other).topic_id == h.topic()


def test_move_across_top_level_topics_starts_a_fresh_session_and_keeps_messages(h) -> None:
    cid = _started(h, h.topic())
    before = h.get(f"/conversations/{cid}/messages").json()["messages"]
    generation = h.store.conversations.generation(cid)
    moved = h.post(f"/conversations/{cid}/move", {"topic_id": h.topic("research")})
    assert moved.status_code == 200 and moved.json()["restart"] is True
    assert h.store.conversations.generation(cid) == generation + 1
    assert h.get(f"/conversations/{cid}/messages").json()["messages"] == before
    closed = _child(h, h.topic())["id"]
    h.post(f"/topics/{closed}/close")
    assert h.post(f"/conversations/{cid}/move", {"topic_id": closed}).json()["error"] == "topic_closed"


def test_trash_interrupts_and_a_send_to_a_trashed_conversation_restores_it(h) -> None:
    h.scripts.set(None, [{"outcome": "reply", "run_s": 5.0}])
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "long"}
                 ).json()["conversation"]["id"]
    deadline = time.monotonic() + 5
    while h.get(f"/conversations/{cid}").json()["run"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    began = time.monotonic()
    trashed = h.post(f"/conversations/{cid}/trash").json()
    assert trashed["trashed_at"] is not None and trashed["closed"] is False
    assert _idle(h, cid)["trashed_at"] is not None and time.monotonic() - began < 4
    assert h.store.conversations.get(cid).closed_at == trashed["trashed_at"], "stored for a later permanent delete"
    topic = next(t for t in h.get("/topics").json()["topics"] if t["id"] == h.topic())
    assert (topic["older"], topic["trashed"]) == (0, 1)
    assert cid in {c["id"] for c in h.get("/conversations", params={"topic": h.topic(), "scope": "trash"}).json()["conversations"]}
    assert cid not in {c["id"] for c in h.get("/conversations", params={"topic": h.topic(), "scope": "all"}).json()["conversations"]}
    r = h.post(f"/conversations/{cid}/messages", {"client_id": str(uuid.uuid4()), "text": "again"})
    assert r.status_code == 201, r.text
    assert h.get(f"/conversations/{cid}").json()["trashed_at"] is None
    assert not [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["kind"] == "failure"]


def test_clear_keeps_messages_and_starts_a_new_session(h) -> None:
    cid = _started(h, h.topic())
    generation = h.store.conversations.generation(cid)
    before = h.get(f"/conversations/{cid}/messages").json()["messages"]
    assert h.post(f"/conversations/{cid}/clear").status_code == 200
    assert h.store.conversations.generation(cid) == generation + 1
    assert h.get(f"/conversations/{cid}/messages").json()["messages"] == before


def test_patch_sets_the_title_and_the_model(h) -> None:
    cid = _started(h, h.topic())
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"title": "Greetings",
                                                                               "model_override": "opus"})
    assert (r.json()["title"], r.json()["title_provisional"], r.json()["model_override"]) == ("Greetings", False, "opus")
    bad = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"model_override": 5})
    assert bad.status_code == 400


def test_patch_sets_and_clears_the_voice_model_apart_from_the_model(h) -> None:
    cid = _started(h, h.topic())
    assert h.get(f"/conversations/{cid}").json()["voice_model_override"] is None, "none until set"
    before = h.store.conversations.get(cid).seq
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"voice_model_override": "sonnet"})
    assert (r.json()["voice_model_override"], r.json()["model_override"]) == ("sonnet", None)
    assert r.json()["seq"] > before, "the change feed carries it"
    assert h.core.runtime.models.conversation_voice_model(cid) == "sonnet"
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"model_override": "opus"})
    assert (r.json()["voice_model_override"], r.json()["model_override"]) == ("sonnet", "opus")
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"voice_model_override": None})
    assert (r.json()["voice_model_override"], r.json()["model_override"]) == (None, "opus")
    for bad in (5, "", " "):
        r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"voice_model_override": bad})
        assert r.status_code == 400, bad


def test_patch_sets_and_clears_the_voice_effort_apart_from_the_effort(h) -> None:
    """2.38: the effort its calls run on; none means medium."""
    cid = _started(h, h.topic())
    assert h.get(f"/conversations/{cid}").json()["voice_effort_override"] is None
    assert h.core.runtime.models.conversation_voice_effort(cid) == "medium"
    before = h.store.conversations.get(cid).seq
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"voice_effort_override": "high"})
    assert (r.json()["voice_effort_override"], r.json()["effort_override"]) == ("high", None)
    assert r.json()["seq"] > before, "the change feed carries it"
    assert h.core.runtime.models.conversation_voice_effort(cid) == "high"
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"voice_effort_override": None})
    assert r.json()["voice_effort_override"] is None
    assert h.core.runtime.models.conversation_voice_effort(cid) == "medium"
    for bad in (5, "", "extreme"):
        r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"voice_effort_override": bad})
        assert r.status_code == 400, bad


def test_patch_sets_and_clears_effort_override(h) -> None:
    cid = _started(h, h.topic())
    assert h.get(f"/conversations/{cid}").json()["effort_override"] is None
    before = h.store.conversations.get(cid).seq
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"effort_override": "high"})
    assert r.status_code == 200
    assert r.json()["effort_override"] == "high"
    assert r.json()["seq"] > before
    assert h.core.runtime.models.conversation_effort(cid) == "high"
    assert h.core.runtime.models.effective_effort("main", cid) == "high"
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"effort_override": None})
    assert r.status_code == 200
    assert r.json()["effort_override"] is None
    for bad in (5, "", "ultra"):
        r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"effort_override": bad})
        assert r.status_code == 400, bad


def test_tool_progress_is_not_a_setting(h) -> None:
    main = h.topic()
    r = h.client.patch(f"/app/v2/topics/{main}", headers=h.headers, json={"settings": {"tool_progress": True}})
    assert r.status_code == 400, "no longer a setting"


def test_a_conversation_carries_the_model_and_context_its_last_turn_left(h) -> None:
    cid = _started(h, h.topic())
    h.store.conversations.touch(cid, context_pct=None, model=None)
    got = h.get(f"/conversations/{cid}").json()
    assert got["model"] is None or isinstance(got["model"], str)
    h.store.conversations.touch(cid, context_pct=37.5, model="claude-opus-5-5")
    got = h.get(f"/conversations/{cid}").json()
    assert (got["model"], got["context_pct"]) == ("claude-opus-5-5", 37.5)


# --- compact (2.26) ---

def _messages_until(h, cid: str, kind: str) -> list[dict]:
    deadline = time.monotonic() + 10
    while True:
        got = h.get(f"/conversations/{cid}/messages").json()["messages"]
        if any(m["kind"] == kind for m in got):
            return got
        assert time.monotonic() < deadline, got
        time.sleep(0.02)


def test_compact_runs_compact_and_marks_where_the_summary_starts(h, monkeypatch) -> None:
    from claude_assistant.scripted import ScriptedProcess

    plain = ScriptedProcess.send_message

    async def send(self, content, **kwargs):
        if content == "/compact":
            assert h.store.conversations.facts([cid])[cid].compaction == "running"
            self.context_pct = 3.0  # the compact_boundary's reading
        return await plain(self, content, **kwargs)

    monkeypatch.setattr(ScriptedProcess, "send_message", send)
    cid = _started(h, h.topic())
    h.store.conversations.touch(cid, context_pct=62.0)
    r = h.post(f"/conversations/{cid}/compact")
    assert r.status_code == 202, r.text
    v2_valid("Conversation", r.json())
    marked = [m for m in _messages_until(h, cid, "compaction") if m["kind"] == "compaction"]
    assert [m["text"] for m in marked] == ["Compacted · context 62% → 3%"]
    assert _idle(h, cid)["run"] == "idle"


def test_compact_without_a_post_reading_clears_context_and_notes_prior_pct(h, monkeypatch) -> None:
    """A backend that confirms ``/compact`` without a post-compaction usage reading (OpenCode) clears the stored
    context and labels the divider ``was 27%`` rather than repeating ``27% → 27%``."""
    from claude_assistant.idle_compaction import Compacted
    from claude_assistant.scripted import ScriptedProcess

    assert Compacted(27.0, 3.0, idle=False).text == "Compacted · context 27% → 3%"
    assert Compacted(27.0, None, idle=False).text == "Compacted · context was 27%"
    assert Compacted(None, 3.0, idle=False).text == "Compacted · context now 3%"
    assert Compacted(None, None, idle=False).text == "Compacted"
    assert Compacted(27.0, None, idle=True).text == "Compacted while idle · context was 27%"

    plain = ScriptedProcess.send_message

    async def send(self, content, **kwargs):
        if content == "/compact":
            self.context_pct = None
        return await plain(self, content, **kwargs)

    monkeypatch.setattr(ScriptedProcess, "send_message", send)
    cid = _started(h, h.topic())
    h.store.conversations.touch(cid, context_pct=27.0)
    assert h.post(f"/conversations/{cid}/compact").status_code == 202
    marked = [m for m in _messages_until(h, cid, "compaction") if m["kind"] == "compaction"]
    assert [m["text"] for m in marked] == ["Compacted · context was 27%"]
    assert _idle(h, cid)["context_pct"] is None


def test_compact_waits_for_the_running_turn(h) -> None:
    h.scripts.set(None, [{"run_s": 0.5, "text": "done"}])
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "work"}
                 ).json()["conversation"]["id"]
    assert h.post(f"/conversations/{cid}/compact").status_code == 202
    deadline = time.monotonic() + 3
    while h.get(f"/conversations/{cid}").json().get("compaction") != "queued":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    shown = [m["text"] if m["kind"] == "text" else m["kind"] for m in _messages_until(h, cid, "compaction")]
    assert shown.index("done") < shown.index("compaction")


def test_compact_that_did_nothing_says_why(h, monkeypatch) -> None:
    from claude_assistant.turn_events import TurnResult
    from claude_assistant.scripted import ScriptedProcess

    plain = ScriptedProcess.send_message

    async def send(self, content, **kwargs):
        if content == "/compact":
            return TurnResult("Not enough messages to compact.")
        return await plain(self, content, **kwargs)

    monkeypatch.setattr(ScriptedProcess, "send_message", send)
    cid = _started(h, h.topic())
    assert h.post(f"/conversations/{cid}/compact").status_code == 202
    deadline = time.monotonic() + 10
    while not [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"]
               if m["text"] == "Not enough messages to compact."]:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert not [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["kind"] == "compaction"]


def test_compact_is_refused_in_a_closed_topic_and_404_for_an_unknown_conversation(h) -> None:
    assert h.post("/conversations/c_nope/compact").status_code == 404
    child = _child(h, h.topic())
    cid = _started(h, child["id"])
    assert h.post(f"/topics/{child['id']}/close").status_code == 200
    assert h.post(f"/conversations/{cid}/compact").status_code == 409
