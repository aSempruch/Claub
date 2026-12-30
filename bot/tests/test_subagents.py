"""Subagents (protocol 2.35, schema 22; docs/superpowers/specs/2026-12-16-subagents-design.md): an agent starts a
background conversation on any model, and its result is handed back to the parent."""
from __future__ import annotations

import json
import time
import uuid

import pytest

from claude_assistant.embedded_mcp import harness_mcp_config
from claude_assistant.features import Subagents
from claude_assistant.store.conversations import EPHEMERAL_S
from claude_assistant.subagents import MAX_RUNNING, RESULT_CAP, SubagentError, notification
from tests.fakes import V2Harness, harness_auth, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _wait(h, check, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while True:
        value = h.run(_value, check)
        if value:
            return value
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


async def _value(check):
    return check()


def _idle(h, cid: str) -> None:
    _wait(h, lambda: h.store.conversations.get(cid).state == "idle" and not h.core.runtime.is_running(cid)
          and not h.core.runtime.is_queued(cid))


def _parent(h, text: str = "plan the work") -> str:
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": text}
                 ).json()["conversation"]["id"]
    _idle(h, cid)
    return cid


def _start(h, parent: str, **kw) -> dict:
    kw.setdefault("description", "Audit the deps")
    kw.setdefault("prompt", "List the stale dependencies")

    async def go():
        return h.core.subagents.start("main", parent, **kw)
    return h.run(go)


def _card(h, parent: str, sid: str) -> dict:
    return h.core.subagents.card(parent, sid)


def _said(h, cid: str, kind: str | None = None) -> list[str]:
    """What was said in *cid*: to its agent only, when *kind* is given."""
    return [m.said for m in h.store.messages.said_in(cid)
            if kind is None or (m.kind == kind and m.role == "user")]


def test_start_makes_a_hidden_subagent_in_the_topic_and_runs_its_prompt(h) -> None:
    parent = _parent(h)
    h.scripts.set(None, [])
    started = _start(h, parent, prompt="List the stale dependencies")
    sid = started["subagent_id"]
    sub = h.store.conversations.get(sid)
    assert sub.parent_id == parent and sub.origin == "subagent" and sub.hidden and sub.ephemeral
    assert sub.topic_id == h.store.conversations.get(parent).topic_id
    assert sub.title == "Audit the deps"
    assert h.get(f"/conversations/{sid}").status_code == 404, "no list or lookup shows it"
    assert sid not in [c["id"] for c in h.get("/conversations?scope=all").json()["conversations"]]
    _wait(h, lambda: _card(h, parent, sid)["status"] == "completed")
    said = _said(h, sid)
    assert said[0] == "List the stale dependencies", "the transcript keeps the prompt as given"
    assert said[1].startswith("echo: [Claub subagent: you are a subagent of conversation " + parent)


def test_the_handback_runs_a_parent_turn_after_a_wake_notice(h) -> None:
    parent = _parent(h)
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: any("<subagent-notification>" in s for s in _said(h, parent, "subagent")))
    handback = next(s for s in _said(h, parent, "subagent") if "<subagent-notification>" in s)
    assert f"<subagent-id>{sid}</subagent-id>" in handback and "<status>completed</status>" in handback
    assert "<description>Audit the deps</description>" in handback and "echo: [Claub subagent" in handback
    _idle(h, parent)
    messages = h.get(f"/conversations/{parent}/messages").json()["messages"]
    kinds = [m["kind"] for m in messages]
    assert "subagent" in kinds and "wake" in kinds
    assert kinds.index("wake") > kinds.index("subagent")
    assert messages[-1]["role"] == "agent" and messages[-1]["text"].startswith("echo: <subagent-notification>")
    turns = [r["kind"] for r in h.store.turns.for_conversation(parent)]
    assert turns[-1] == "subagent"


def test_the_card_follows_the_subagent_and_the_wire_carries_it(h) -> None:
    parent = _parent(h)
    h.scripts.set(None, [{"run_s": 0.5, "text": "Three are stale.\nDetails follow."}])
    sid = _start(h, parent, model="sonnet")["subagent_id"]
    running = next(m for m in h.get(f"/conversations/{parent}/messages").json()["messages"] if m["kind"] == "subagent")
    v2_valid("Message", running)
    assert running["subagent"]["status"] == "running" and running["subagent"]["model"] == "sonnet"
    assert running["role"] == "notice" and "Audit the deps" in running["text"]
    conversation = h.get(f"/conversations/{parent}").json()
    assert [t["kind"] for t in conversation["background_tasks"]] == ["subagent"]
    assert conversation["background_tasks"][0]["id"] == sid
    assert conversation["background_tasks"][0]["detail"] == "List the stale dependencies"
    assert conversation["bucket"] == "running", "a parent with a running subagent is still at work"
    _wait(h, lambda: _card(h, parent, sid)["status"] == "completed")
    done = next(m for m in h.get(f"/conversations/{parent}/messages").json()["messages"] if m["kind"] == "subagent")
    assert done["id"] == running["id"] and done["seq"] > running["seq"]
    assert done["subagent"]["summary"] == "Three are stale." and done["subagent"]["ended_at"] is not None
    listed = h.get(f"/conversations/{parent}/subagents").json()
    v2_valid("SubagentList", listed)
    assert [s["id"] for s in listed["subagents"]] == [sid]
    transcript = h.get(f"/conversations/{parent}/subagents/{sid}").json()
    v2_valid("SubagentTranscript", transcript)
    assert [m["role"] for m in transcript["messages"]] == ["user", "agent"]
    assert transcript["messages"][0]["text"] == "List the stale dependencies"
    assert transcript["messages"][1]["text"] == "Three are stale.\nDetails follow."
    assert h.get(f"/conversations/{parent}/subagents/c_nope").status_code == 404
    other = _parent(h, "something else")
    assert h.get(f"/conversations/{other}/subagents/{sid}").status_code == 404
    assert "subagents" in h.app.v2.capabilities()
    _wait(h, lambda: not h.store.conversations.get(parent).background)


def test_a_result_while_the_parent_is_busy_steers_into_its_turn(h) -> None:
    parent = _parent(h)
    h.scripts.set(parent, [{"run_s": 2.0}])
    h.scripts.set(None, [{"run_s": 0.1, "text": "done quickly"}])
    h.post(f"/conversations/{parent}/messages", {"client_id": str(uuid.uuid4()), "text": "keep going"})
    _wait(h, lambda: h.core.runtime.is_running(parent))
    _start(h, parent)
    _idle(h, parent)
    reply = h.get(f"/conversations/{parent}/messages").json()["messages"][-1]
    assert reply["role"] == "agent" and "keep going" in reply["text"] and "done quickly" in reply["text"], \
        "the handback joined the running turn"
    assert [r["kind"] for r in h.store.turns.for_conversation(parent)].count("subagent") == 0


def test_results_that_come_in_together_are_one_turn(h) -> None:
    parent = _parent(h)

    async def two():
        sub = h.core.subagents
        for n in (1, 2):
            await sub.hand_back("main", parent, {"id": f"c_s{n}", "description": f"job {n}", "model": None,
                                                 "status": "completed"},
                                "completed", notification({"id": f"c_s{n}", "description": f"job {n}"}, "completed",
                                                          f"result {n}", duration_s=1))
    h.run(two)
    _wait(h, lambda: any("result 2" in s for s in _said(h, parent, "subagent")))
    _idle(h, parent)
    handbacks = [s for s in _said(h, parent, "subagent") if "<subagent-notification>" in s]
    assert len(handbacks) == 1 and "result 1" in handbacks[0] and "result 2" in handbacks[0]
    assert any(m["kind"] == "wake" and "2 background results" in m["text"]
               for m in h.get(f"/conversations/{parent}/messages").json()["messages"])


def test_stop_hands_back_stopped(h) -> None:
    parent = _parent(h)
    h.scripts.set(None, [{"run_s": 30}])
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: h.core.runtime.is_running(sid))
    assert h.run(h.core.subagents.stop, parent, sid) is True
    _wait(h, lambda: _card(h, parent, sid)["status"] == "stopped")
    _wait(h, lambda: any("<status>stopped</status>" in s for s in _said(h, parent, "subagent")))
    assert h.run(h.core.subagents.stop, parent, sid) is False


def test_a_failed_turn_hands_back_failed(h) -> None:
    parent = _parent(h)
    h.scripts.set(None, [{"outcome": "fail", "text": "boom"}])
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: _card(h, parent, sid)["status"] == "failed")
    _wait(h, lambda: any("<status>failed</status>" in s and "boom" in s for s in _said(h, parent, "subagent")))


def test_message_runs_another_turn_that_hands_back_again(h) -> None:
    parent = _parent(h)
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: _card(h, parent, sid)["status"] == "completed")
    _idle(h, parent)
    assert h.run(h.core.subagents.message, "main", parent, sid, "now fix them") == "queued"
    _wait(h, lambda: sum("<subagent-notification>" in s for s in _said(h, parent, "subagent")) == 2)
    assert "now fix them" in _said(h, sid)
    with pytest.raises(SubagentError):
        h.run(h.core.subagents.message, "main", parent, "c_unknown", "hi")


def test_depth_one_and_the_cap(h) -> None:
    parent, another = _parent(h), _parent(h, "another")
    h.scripts.set(None, [{"run_s": 30}] * (MAX_RUNNING + 1))
    sids = [_start(h, parent, description=f"job {n}")["subagent_id"] for n in range(MAX_RUNNING)]
    with pytest.raises(SubagentError, match="most"):
        _start(h, parent)
    with pytest.raises(SubagentError, match="cannot start subagents"):
        h.run(_value, lambda: h.core.subagents.start("main", sids[0], description="x", prompt="y"))
    with pytest.raises(SubagentError, match="model"):
        _start(h, another, model="  ")
    for sid in sids:
        h.run(h.core.subagents.stop, parent, sid)


def test_a_subagent_process_gets_no_schedules_reach_or_subagents(h) -> None:
    parent = _parent(h)
    sid = _start(h, parent)["subagent_id"]
    builder = h.core.runtime.builder
    mine = builder._identity("main", sid, h.core.runtime.settings_for("main", sid))["harness_mcp"]["mcpServers"]
    theirs = builder._identity("main", parent, h.core.runtime.settings_for("main", parent))["harness_mcp"]["mcpServers"]
    assert "subagents" in theirs and "schedules" in theirs and "reach" in theirs
    assert not {"subagents", "schedules", "reach"} & set(mine)
    assert "memory" in mine and "topics" in mine
    assert harness_mcp_config(1, harness_auth(), "a", "c", [Subagents().harness_servers()[0]])["mcpServers"]["subagents"]["url"] \
        .endswith("/subagents/mcp")


def test_a_restart_marks_running_subagents_interrupted_and_the_wake_lists_them(h) -> None:
    from claude_assistant.continuations import restart_wake_prompt

    parent = _parent(h)
    h.scripts.set(None, [{"run_s": 30}])
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: h.core.runtime.is_running(sid))
    stored = h.store.conversations.get(parent).background
    assert [t["kind"] for t in stored] == ["subagent"]
    assert h.core.subagents.interrupted_by_restart() == [sid]
    assert _card(h, parent, sid)["status"] == "interrupted"
    prompt = restart_wake_prompt(stored, started_at=time.time())
    assert sid in prompt and "message_subagent" in prompt
    h.run(h.core.subagents.stop, parent, sid)


def test_deleting_the_parent_deletes_its_subagents_and_expiry_waits_for_the_parent(h) -> None:
    parent = _parent(h)
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: _card(h, parent, sid)["status"] == "completed")
    _idle(h, parent)
    session = "subagent-session"
    h.store.sessions.set(sid, session, "/claub/workspace")
    then = time.time() - EPHEMERAL_S - 60
    h.store.db.execute("UPDATE conversations SET last_activity_at=?, updated_at=? WHERE id=?", (then, then, sid))
    h.store.db.execute("UPDATE conversations SET state='running' WHERE id=?", (parent,))
    assert sid not in [c.id for c in h.store.conversations.expired()], "its parent is busy"
    h.store.db.execute("UPDATE conversations SET state='idle' WHERE id=?", (parent,))
    assert sid in [c.id for c in h.store.conversations.expired()]
    sessions = h.store.conversations.delete(parent)
    assert h.store.conversations.get(sid) is None
    assert (session, "/claub/workspace", "claude") in sessions


def test_trash_stops_running_subagents(h) -> None:
    parent = _parent(h)
    h.scripts.set(None, [{"run_s": 30}])
    sid = _start(h, parent)["subagent_id"]
    _wait(h, lambda: h.core.runtime.is_running(sid))
    assert h.post(f"/conversations/{parent}/trash").status_code == 200
    _wait(h, lambda: _card(h, parent, sid)["status"] == "stopped")


def test_the_notification_cuts_a_long_result() -> None:
    text = notification({"id": "c_x", "description": "d", "model": "m"}, "completed", "x" * (RESULT_CAP + 50),
                        duration_s=3)
    assert len(text) < RESULT_CAP + 500 and "cut at" in text and "<model>m</model>" in text


def test_the_server_tools(h) -> None:
    from claude_assistant.subagents_server import create_subagents_server
    from tests.fakes import harness_request

    parent = _parent(h)
    server = create_subagents_server(h.core.subagents, h.core.runtime.known, auth=harness_auth())
    tools = {t.name for t in h.run(server.list_tools)} if hasattr(server, "list_tools") else None
    if tools is not None:
        assert tools >= {"start_subagent", "message_subagent", "stop_subagent", "list_subagents"}
    h.core.runtime.builder.__dict__["harness_auth"] = harness_auth()
    request = harness_request("main", parent)

    async def call(name, **kw):
        tool = await server.get_tool(name)
        return await tool.fn(**kw, request=request)
    started = json.loads(h.run(call, "start_subagent", description="Look around", prompt="Read the README"))
    assert set(started) == {"subagent_id", "model"}
    listed = json.loads(h.run(call, "list_subagents"))
    assert [s["id"] for s in listed] == [started["subagent_id"]]
    assert h.run(call, "message_subagent", subagent_id="c_nope", message="x").startswith("Error:")


@pytest.mark.parametrize("model, backend", [("gemini-3-pro", "agy"), ("agy/gemini-3-flash", "agy"),
                                            ("gpt-5.6-luna", "codex"), ("sonnet", "claude")])
def test_the_model_asked_for_picks_the_subagents_backend(h, model, backend) -> None:
    from claude_assistant.providers import backend_of

    parent = _parent(h)
    h.scripts.set(None, [{"run_s": 30}])
    started = _start(h, parent, model=model)
    sid = started["subagent_id"]
    assert started["model"] == model
    assert backend_of(h.core.runtime.models.effective_model("main", sid)) == backend
    assert backend_of(h.core.runtime.models.effective_model("main", parent)) == "claude", "the parent keeps its own"
    h.run(h.core.subagents.stop, parent, sid)


def _until(check, timeout: float = 10.0):
    """*check*'s first true value, asked from outside the loop (it makes requests)."""
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return value


def test_a_running_subagents_steps_are_watched_live(h) -> None:
    parent = _parent(h)
    h.scripts.set(None, [{"run_s": 3, "activity": [{"tool": "Bash", "detail": "make"}]}])
    sid = _start(h, parent)["subagent_id"]
    url = f"/conversations/{parent}/background/{sid}"
    _until(lambda: (r := h.get(url)).status_code == 200 and r.json()["items"])
    view = h.get(url).json()
    v2_valid("BackgroundView", view)
    assert view["items"][0]["tool"] == "Bash" and view["running"] == [view["items"][0]["id"]]
    _until(lambda: h.get(url).status_code == 404)


def test_saved_subagent_applies_role_defaults_and_overrides_across_backends(h) -> None:
    parent = _parent(h)
    topic_dir = h.core.runtime.layout.folder_path(h.topic())
    sub_dir = topic_dir / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / "reviewer.md").write_text(
        "---\n"
        "name: reviewer\n"
        "description: Sharp resume reviewer\n"
        "model: gemini-3-pro\n"
        "effort: high\n"
        "allowed-tools:\n"
        "  - Read\n"
        "  - WebSearch\n"
        "---\n"
        "You are a blunt reviewer.\n"
    )
    seen_contexts: list[str] = []
    real_factory = h.core.runtime.builder.process_factory

    def spy_factory(agent, conv, **kwargs):
        seen_contexts.append(kwargs.get("call_context", ""))
        return real_factory(agent, conv, **kwargs)

    h.core.runtime.builder.process_factory = spy_factory

    # Unknown subagent name fails cleanly and lists available ones.
    with pytest.raises(SubagentError, match="unknown saved subagent.*reviewer"):
        _start(h, parent, subagent="nope", prompt="Check this")

    # Saved subagent defaults model, effort, and description, and injects its role prompt.
    started = _start(h, parent, description="", subagent="reviewer", prompt="Review bullet 1")
    sid = started["subagent_id"]
    assert started["subagent"] == "reviewer"
    assert started["model"] == "gemini-3-pro"
    assert h.core.runtime.models.effective_effort("main", sid) == "high"
    _wait(h, lambda: _card(h, parent, sid)["status"] == "completed")
    assert any("## Subagent role: reviewer" in ctx and "You are a blunt reviewer." in ctx
               and "Allowed tools: Read, WebSearch" in ctx for ctx in seen_contexts)

    # Caller model and effort override the definition's defaults.
    started2 = _start(h, parent, description="Quick check", subagent="reviewer",
                      model="sonnet", effort="low", prompt="Review bullet 2")
    sid2 = started2["subagent_id"]
    assert started2["model"] == "sonnet"
    assert h.core.runtime.models.effective_effort("main", sid2) == "low"
    _wait(h, lambda: _card(h, parent, sid2)["status"] == "completed")
    _idle(h, parent)


def test_saved_subagent_narrows_mcp_and_agy_policy(tmp_path) -> None:
    from claude_assistant.agy_policy import build_policy, evaluate_tool_call
    from claude_assistant.grants import Granted
    from claude_assistant.process_builder import filter_mcp_for_subagent

    given = Granted(
        servers={"browser": {"command": "b"}, "google": {"command": "g"}},
        allowed_tools=["mcp__google__search"],
        denied_tools=[],
        allowed_servers=frozenset({"browser"}),
        narrowed=frozenset({"google"}),
    )
    harness = {"mcpServers": {"memory": {"url": "http://127.0.0.1:9400/memory/mcp"},
                              "topics": {"url": "http://127.0.0.1:9400/topics/mcp"}}}

    # Read-only subagent gets no MCP servers at all.
    g0, h0 = filter_mcp_for_subagent(given, harness, ("Read", "WebSearch"))
    assert g0.servers == {} and g0.allowed_tools == [] and h0 is None

    # Explicit MCP entries keep only matching servers/tools.
    g1, h1 = filter_mcp_for_subagent(given, harness, ("Read", "mcp__memory__*", "mcp__browser__browser_snapshot"))
    assert set(g1.servers) == {"browser"} and g1.allowed_servers == frozenset()
    assert g1.allowed_tools == ["mcp__browser__browser_snapshot"]
    assert set(h1["mcpServers"]) == {"memory"}

    # agy_policy narrows built-in and MCP tools for a saved subagent.
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "settings.json").write_text(json.dumps({
        "permissions": {"allow": ["Read", "Write", "Edit", "WebSearch", "WebFetch", "Agent", "mcp__memory__*"]},
    }))
    ws = tmp_path / "ws"
    ws.mkdir()
    policy = build_policy(
        workspace=ws, config_dir=cfg,
        granted_mcp={"mcpServers": g1.servers},
        harness_mcp=h1,
        allowed_tools_additional=g1.allowed_tools,
        mcp_servers_allowed=g1.allowed_servers,
        subagent_tools=("Read", "WebSearch", "mcp__memory__*", "mcp__browser__browser_snapshot"),
    )
    assert evaluate_tool_call(policy, "read_file", {"Path": str(ws / "a.txt")})[0]
    assert not evaluate_tool_call(policy, "grep_search", {"SearchPath": str(ws)})[0]
    assert not evaluate_tool_call(policy, "write_file", {"Path": str(ws / "a.txt")})[0]
    assert evaluate_tool_call(policy, "search_web", {"query": "test"})[0]
    assert not evaluate_tool_call(policy, "read_url", {"Url": "https://example.com"})[0]
    assert evaluate_tool_call(policy, "call_mcp_tool", {"ServerName": "browser", "ToolName": "browser_snapshot"})[0]
    assert not evaluate_tool_call(policy, "call_mcp_tool", {"ServerName": "browser", "ToolName": "browser_click"})[0]
