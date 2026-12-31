"""Protocol v2's read endpoints and its gate: Access auth, the client version, capabilities (plan task 7)."""
from __future__ import annotations

import json
import time

import pytest

from claude_assistant.app_connector import AppConnector
from tests.fakes import ACCESS_PHONE, V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _app_conversation(h: V2Harness, topic_id: str, title: str, *, age: float = 0.0) -> str:
    cid = h.store.conversations.create(topic_id, "chat", link=("app", None), title=title).id
    h.store.messages.record(cid, "agent", "chat", shown=f"{title} says hi", said="hi")
    if age:
        h.store.db.execute("UPDATE conversations SET last_activity_at=?, read_through=(SELECT max(id) FROM messages"
                           " WHERE conversation_id=?) WHERE id=?", (time.time() - age, cid, cid))
    return cid


def test_sync_holds_the_whole_tree_and_only_live_or_pinned_conversations(h) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    recent = _app_conversation(h, child.id, "Rome")
    old = _app_conversation(h, h.topic(), "Old news", age=3 * 86400)
    pinned = _app_conversation(h, h.topic(), "Kept", age=3 * 86400)
    h.store.db.execute("INSERT INTO settings(key, value) VALUES ('pins', ?)",
                       ('{"items": [{"kind": "conversation", "id": "%s"}]}' % pinned,))
    r = h.get("/sync")
    assert r.status_code == 200, r.text
    sync = r.json()
    v2_valid("SyncResponse", sync)
    assert {t["id"] for t in sync["topics"]} == {t.id for t in h.store.topics.all()}
    listed = {c["id"]: c for c in sync["conversations"]}
    assert set(listed) == {recent, pinned} and old not in listed
    assert listed[recent]["topic_path"] == [
        {"id": h.topic(), "title": "Main", "color": "red", "emoji": None, "icon_path": None}, {"id": child.id, "title": "Trips", "color": "red", "emoji": None, "icon_path": None}]
    assert listed[recent]["attention"] == "needs_you" and listed[recent]["bucket"] == "needs_you"
    assert listed[pinned]["pinned"] and listed[pinned]["live"]
    assert sync["seq"] == h.store.feed.newest() and all(t["seq"] <= sync["seq"] for t in sync["topics"])
    assert sync["call"] is None and sync["pins"]["items"] == [{"kind": "conversation", "id": pinned}]


def test_resolved_names_the_topic_each_value_comes_from(h) -> None:
    main = h.topic()
    child = h.store.topics.create_child(main, "Trips", actor="test")
    h.store.topics.set_setting(child.id, "effort", "high", actor="test")
    h.store.topics.set_setting(main, "voice", {"name": "ember"}, actor="test")
    h.store.topics.set_setting(child.id, "voice", {"model": "haiku"}, actor="test")
    topic = h.get(f"/topics/{child.id}").json()
    v2_valid("Topic", topic)
    resolved = topic["resolved"]
    assert resolved["effort"] == {"value": "high", "from": child.id}
    assert resolved["color"] == {"value": "red", "from": main}
    assert resolved["voice"] == {"value": {"name": "ember", "model": "haiku"}, "from": child.id}
    assert resolved["notify"] == {"value": "all", "from": None} and resolved["ceiling"] == {"value": "nag", "from": None}
    assert topic["settings"] == {"effort": "high", "voice": {"model": "haiku"}}
    tops = [t for t in h.get("/topics").json()["topics"] if t["parent_id"] == h.store.topics.root().id]
    assert [t["settings"]["color"] for t in sorted(tops, key=lambda t: t["position"])] == ["red", "orange"]
    assert h.get("/topics/t_nosuch").json()["error"] == "unknown_topic"


def test_a_topic_shows_the_voice_model_its_calls_default_to(h) -> None:
    """The instance's voice model, whatever provider the topic's chats run on; else the topic's own model."""
    def voice(topic_id: str) -> dict:
        topic = h.get(f"/topics/{topic_id}").json()
        v2_valid("Topic", topic)
        return topic["resolved"]["voice"]

    main = h.topic()
    h.store.topics.set_setting(main, "model", "gpt-6-luna", actor="test")
    wire = h.app.v2.wire
    wire.defaults["voice_models"] = {}
    assert voice(main) == {"value": {"model": "gpt-6-luna"}, "from": None}, "no voice model anywhere: the chat's"
    wire.defaults["voice_models"] = {"claude": "claude-sonnet-5", "gemini": "gemini-4-hydrogen"}
    assert voice(main) == {"value": {"model": "claude-sonnet-5"}, "from": None}
    h.store.topics.set_setting(main, "voice", {"effort": "low"}, actor="test")
    assert voice(main) == {"value": {"effort": "low", "model": "claude-sonnet-5"}, "from": main}
    h.store.topics.set_setting(main, "model", "gemini-4-neon", actor="test")
    assert voice(main)["value"]["model"] == "gemini-4-hydrogen"
    h.store.topics.set_setting(main, "voice", {"model": "haiku"}, actor="test")
    assert voice(main)["value"] == {"model": "haiku"}
    # A private machine's calls stay on its own model.
    h.store.topics.set_setting(main, "voice", None, actor="test")
    h.store.topics.set_setting(main, "model", "local/qwen4", actor="test")
    wire.machines = {"home": {"host": "home", "private": True}}
    h.store.db.execute("UPDATE topics SET machine='home' WHERE id=?", (main,))
    assert voice(main)["value"] == {"model": "local/qwen4"}


def test_a_discord_only_conversation_is_not_listed(h) -> None:
    discord = h.store.conversations.create(h.topic(), "chat", link=("discord", "42")).id
    h.store.messages.record(discord, "user", "chat", shown="shown somehow", said="x")
    shown = _app_conversation(h, h.topic(), "In the app")
    listed = h.get("/conversations", params={"scope": "all"}).json()
    v2_valid("ConversationsResponse", listed)
    assert [c["id"] for c in listed["conversations"]] == [shown]
    assert h.get(f"/conversations/{discord}").status_code == 404
    assert h.get(f"/conversations/{discord}/messages").json()["error"] == "unknown_conversation"


def test_messages_page_by_message_id(h) -> None:
    cid = _app_conversation(h, h.topic(), "Long")
    for i in range(6):
        h.store.messages.record(cid, "agent", "chat", shown=f"line {i}", said="x")
    every = h.get(f"/conversations/{cid}/messages", params={"limit": 200}).json()
    v2_valid("MessagesResponse", every)
    ids = [m["id"] for m in every["messages"]]
    assert len(ids) == 7 and all(i.startswith("m_") for i in ids)
    page = h.get(f"/conversations/{cid}/messages", params={"before": ids[3], "limit": 2}).json()
    assert [m["id"] for m in page["messages"]] == ids[1:3] and page["has_before"] and page["has_after"]
    assert h.get(f"/conversations/{cid}/messages", params={"around": "m_999999"}).status_code == 404
    assert h.get(f"/conversations/{cid}/messages", params={"before": ids[1], "after": ids[2]}).status_code == 400


def test_v2_refuses_a_bearer_and_a_stranger(h) -> None:
    r = h.client.get("/app/v2/sync", headers={"Authorization": f"Bearer {h.TOKEN}"})
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"
    v2_valid("Error", r.json())
    assert h.client.get("/app/v1/agents", headers=h.headers).status_code == 404  # there is no v1
    phone = {"Cf-Access-Jwt-Assertion": h.keys.token(common_name=ACCESS_PHONE, sub="")}
    assert h.client.get("/app/v2/topics", headers=phone).status_code == 200
    stranger = {"Cf-Access-Jwt-Assertion": h.keys.token(email="mallory@example.com")}
    assert h.client.get("/app/v2/topics", headers=stranger).status_code == 401


def test_a_too_old_client_gets_426_with_the_minimum(h) -> None:
    r = h.get("/sync", headers={"X-Claub-Client": "web/2"})
    assert r.status_code == 426
    assert r.json()["error"] == "client_too_old" and r.json()["details"] == {"min": "web/3"}
    assert h.get("/sync", headers={"X-Claub-Client": "android/1"}).status_code == 200  # no minimum for it


def test_sync_names_the_protocol_and_the_capabilities(h) -> None:
    server = h.get("/sync").json()["server"]
    assert server["protocol"] == {"major": 2, "minor": 53}
    assert server["capabilities"] == ["background_view", "instructions", "prepare", "route", "subagents", "top_level"]
    assert server["push"] == {"fcm": "ok", "webpush": "none"}


def test_models_returns_catalog(h, monkeypatch) -> None:
    from claude_assistant import model_catalog
    from claude_assistant.providers import ModelOption

    async def fake_get_models(*, force: bool = False, providers=None):
        return [
            ModelOption("opus", "Opus 5.5"),
            ModelOption("gemini-4-neon", "Gemini 4 Neon"),
            ModelOption("haiku", "Haiku"),
        ]

    monkeypatch.setattr(model_catalog, "get_models", fake_get_models)
    body = h.get("/models").json()
    v2_valid("ModelsResponse", body)
    assert body == {
        "models": [
            {"value": "opus", "label": "Opus 5.5", "backend": "claude", "pinned": True},
            {"value": "gemini-4-neon", "label": "Gemini 4 Neon", "backend": "agy", "pinned": True},
            {"value": "haiku", "label": "Haiku", "backend": "claude", "pinned": False},
        ],
    }


def test_without_app_access_v2_refuses_every_request(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch)
    try:
        bare = AppConnector(h.core, port=0, reach=h.reach, push=h.push, files_dir=h.store.path.parent / "app-files")
        from starlette.testclient import TestClient

        with TestClient(bare.app) as client:
            for path in ("/app/v2/sync", "/app/v2/topics", "/app/v2/status"):
                r = client.get(path, headers=h.headers)
                assert r.status_code == 401 and r.json()["error"] == "unauthorized", path
    finally:
        h.close()


def test_settings_pins_and_status(h) -> None:
    settings = h.get("/settings").json()
    v2_valid("Settings", settings)
    assert settings["default_ceiling"] == "nag" and settings["quiet_hours"] is None
    v2_valid("Pins", h.get("/pins").json())
    assert h.get("/status").status_code == 200


def test_schedules_carry_a_summary_and_a_running_conversation_its_start(h) -> None:
    h.store.schedules.create(h.topic(), kind="cron", cron="30 9 * * 1-5", prompt="Market open", next_fire_at=time.time() + 60)
    sync = h.get("/sync").json()
    v2_valid("SyncResponse", sync)
    assert [s["summary"] for s in sync["schedules"]] == ["Weekdays 9:30"]
    cid = _app_conversation(h, h.topic(), "Busy")
    turn = h.store.turns.queue(cid, "chat")
    h.store.conversations.set_state(cid, "queued")
    queued = h.get(f"/conversations/{cid}").json()
    assert queued["run_started_at"] == h.store.turns.get(turn)["queued_at"]
    h.store.turns.start(turn)
    h.store.conversations.set_state(cid, "running")
    assert h.get(f"/conversations/{cid}").json()["run_started_at"] == h.store.turns.get(turn)["started_at"]
    h.store.turns.end(turn, "replied")
    h.store.conversations.set_state(cid, "idle")
    assert h.get(f"/conversations/{cid}").json()["run_started_at"] is None


def test_keys_unavailable_is_503_with_retry_after_through_a_route(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch)
    try:
        def down(url):
            raise OSError("unreachable")

        h.app.v2.auth.verifier._fetch = down
        r = h.get("/sync")
        assert r.status_code == 503 and r.json()["error"] == "unavailable"
        v2_valid("Error", r.json())
        assert int(r.headers["retry-after"]) >= 1 and r.json()["details"]["retry_after_s"] >= 1
    finally:
        h.close()


def test_a_top_level_topic_made_after_start_gets_its_colour_when_first_served(h) -> None:
    """Review note: a colour is stored (and stamped) when a top-level topic is first served, not only at start."""
    root = h.store.topics.root().id
    h.store.db.execute("INSERT INTO topics(id, parent_id, agent, title, position, created_at, updated_at)"
                       " VALUES ('t_late', ?, 'late', 'Late', 2, 1, 1)", (root,))
    cursor = h.get("/sync").json()["seq"]
    topic = h.get("/topics/t_late").json()
    assert topic["settings"]["color"] == "amber"
    items = h.get("/changes", params={"after": cursor - 1 if cursor else 0}).json()["items"]
    assert any(i["type"] == "topic" and i["topic"]["id"] == "t_late" and i["topic"]["settings"].get("color") for i in items)


def test_reminders_of_conversations_v2_does_not_show_are_left_out(h) -> None:
    """Review note: /sync and the feed held reminders pointing at a conversation the client never gets."""
    discord = h.store.conversations.create(h.topic(), "chat", link=("discord", "7")).id
    shown = _app_conversation(h, h.topic(), "Shown")
    cursor = h.get("/sync").json()["seq"]
    for rid, cid in (("r_hidden", discord), ("r_shown", shown)):
        h.store.db.execute(
            "INSERT INTO reminders(id, topic_id, conversation_id, text, reminder, step, top_step, state, created_at,"
            " updated_at, outcomes, call_attempts) VALUES (?, ?, ?, 'x', 1, 'bubble', 'nag', 'open', 1, 1, '[]', 0)",
            (rid, h.topic(), cid))
    assert [r["id"] for r in h.get("/sync").json()["reminders"]] == ["r_shown"]
    items = h.get("/changes", params={"after": cursor}).json()["items"]
    assert [i["reminder"]["id"] for i in items if i["type"] == "reminder"] == ["r_shown"]


def test_reported_servers_are_grantable(h, tmp_path) -> None:
    """A server of the user's own config, reported at init, can be given like Claub's, and is granted whole
    until a topic narrows it."""
    pw = "plugin_playwright_playwright"
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"google": {}}}))
    h.core.runtime.builder.mcp_config = config
    h.store.topics.learn_tools({pw: ["browser_click"]}, reported={pw})
    main = h.topic()
    h.store.topics.set_setting(main, "grants", {"google": ["*"]}, actor="test")
    child = h.store.topics.create_child(main, "Repo", actor="test")
    topic = h.get(f"/topics/{main}").json()
    v2_valid("Topic", topic)
    assert topic["grantable"] == ["google", pw] and topic["tools"][pw] == ["browser_click"]
    assert topic["resolved"]["grants"]["value"] == {"google": ["*"], pw: ["*"]}
    assert h.get(f"/topics/{child.id}").json()["grantable"] == ["google", pw]
    h.store.topics.revoke(main, pw, actor="test")
    assert h.get(f"/topics/{main}").json()["resolved"]["grants"]["value"] == {"google": ["*"], pw: []}
    assert h.get(f"/topics/{child.id}").json()["grantable"] == ["google"]


def test_tools_are_what_the_parent_allows_of_each_connection(h, tmp_path) -> None:
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"google": {}, "notion": {}}}))
    h.core.runtime.builder.mcp_config = config
    main = h.topic()
    child = h.store.topics.create_child(main, "Trips", actor="test")
    grandchild = h.store.topics.create_child(child.id, "Rome", actor="test")
    before = h.get(f"/topics/{child.id}").json()
    v2_valid("Topic", before)
    assert before["grantable"] == ["google", "notion"] and before["tools"] == {"google": [], "notion": []}
    # A process lists its granted servers' tools; each server's list replaces the one learnt before.
    h.store.topics.learn_tools({"google": ["calendar_list"], "notion": ["search"]})
    h.store.topics.learn_tools({"google": ["calendar_list", "gmail_search"]})
    after = h.get(f"/topics/{child.id}").json()
    assert after["tools"] == {"google": ["calendar_list", "gmail_search"], "notion": ["search"]}
    assert after["seq"] > before["seq"]
    h.store.topics.learn_tools({"notion": ["search"]})
    assert h.get(f"/topics/{child.id}").json()["seq"] == after["seq"]
    # Below a topic with its own grants: only what they allow.
    h.store.topics.set_setting(child.id, "grants", {"google": ["gmail_search"], "notion": ["*"]}, actor="test")
    below = h.get(f"/topics/{grandchild.id}").json()
    v2_valid("Topic", below)
    assert below["tools"] == {"google": ["gmail_search"], "notion": ["search"]}
    assert h.get(f"/topics/{h.store.topics.root().id}").json()["tools"] == {}


def test_lists_read_their_conversations_links_and_reminders_in_batches(h) -> None:
    """/sync, /reminders and /search read the conversations, links and titles of all their rows in a query each,
    not one per row."""
    ids = [_app_conversation(h, h.topic(), f"Talk {i}") for i in range(4)]
    for i, cid in enumerate(ids):
        h.store.db.execute(
            "INSERT INTO reminders(id, topic_id, conversation_id, text, reminder, step, top_step, state, created_at,"
            " updated_at, outcomes, call_attempts) VALUES (?, ?, ?, 'x', 1, 'bubble', 'nag', 'open', 1, 1, '[]', 0)",
            (f"r_{i}", h.topic(), cid))
    statements: list[str] = []
    h.store.db._conn.set_trace_callback(statements.append)
    try:
        sync = h.get("/sync").json()
        reminders = h.get("/reminders").json()["reminders"]
        hits = h.get("/search", params={"q": "hi"}).json()["hits"]
    finally:
        h.store.db._conn.set_trace_callback(None)
    assert {c["id"] for c in sync["conversations"]} == set(ids)
    assert {r["id"] for r in sync["reminders"]} == {r["id"] for r in reminders} == {f"r_{i}" for i in range(4)}
    assert {x["conversation_id"] for x in hits} == set(ids) and {x["title"] for x in hits} == {
        f"Talk {i}" for i in range(4)}
    per_row = [s for s in statements if any(f"{q}'{cid}'" in s for cid in ids for q in (
        "FROM connector_links WHERE conversation_id=", "FROM conversations c WHERE c.id=",
        "SELECT * FROM conversations WHERE id="))]
    assert per_row == []


def test_a_pending_continuation_shows_on_its_conversation_and_stamps_it(h) -> None:
    """2.29: an agent's ``continue_here`` (a deploy it queued) is on its conversation until it fires or is cancelled,
    and each of those changes gives the conversation a new seq, so the lists update."""
    cid = _app_conversation(h, h.topic(), "Ship it")
    before = h.get(f"/conversations/{cid}").json()
    assert before["continuation"] is None
    c, _ = h.store.continuations.set(cid, "verify the deploy", due_at=2000.0, now=1000.0)
    queued = h.get(f"/conversations/{cid}").json()
    v2_valid("Conversation", queued)
    assert queued["continuation"] == {"set_at": 1000.0, "due_at": 2000.0, "after_restart": False} and queued["seq"] > before["seq"]
    listed = {x["id"]: x for x in h.get("/sync").json()["conversations"]}
    assert listed[cid]["continuation"] == {"set_at": 1000.0, "due_at": 2000.0, "after_restart": False}
    assert h.store.continuations.claim(c.id, "restart", at=1500.0)
    fired = h.get(f"/conversations/{cid}").json()
    assert fired["continuation"] is None and fired["seq"] > queued["seq"]
    h.store.continuations.set(cid, "again", due_at=3000.0, now=2500.0)
    again = h.get(f"/conversations/{cid}").json()
    h.store.continuations.cancel(cid)
    cancelled = h.get(f"/conversations/{cid}").json()
    assert again["continuation"] is not None and cancelled["continuation"] is None and cancelled["seq"] > again["seq"]
