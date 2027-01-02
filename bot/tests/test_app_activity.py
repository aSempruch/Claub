"""Structured activity, reply deltas and notice kinds (plan step 4, task 13)."""
from __future__ import annotations

import json
import time
import uuid

import pytest

from claude_assistant.steps import activity_item
from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    harness.config = harness.config  # tool progress per test
    yield harness
    harness.close()


def test_items_carry_tool_label_detail_and_changing(tmp_path) -> None:
    read = activity_item(1, "Read", {"file_path": str(tmp_path / "notes" / "index.md")}, False, tmp_path)
    assert (read["tool"], read["label"], read["detail"], read["changing"]) == ("Read", "Read", "notes/index.md", False)
    edit = activity_item(2, "Edit", {"file_path": "/x/a.py"}, True)
    assert edit["changing"] and edit["subagent"] and edit["id"] == "a_2"
    mcp = activity_item(3, "mcp__notion__search", {"query": "fees"}, False)
    assert (mcp["server"], mcp["tool"], mcp["label"], mcp["detail"]) == ("notion", "search", "notion.search", "fees")
    for item in (read, edit, mcp):
        v2_valid("ActivityItem", item)
        assert "-#" not in json.dumps(item)


def _run(h, monkeypatch, *, run_s: float = 0.4):
    h.scripts.set(None, [{"outcome": "reply", "run_s": run_s, "text": "The blue one is cheaper.",
                          "activity": [{"tool": "Read", "detail": "notes/funds.md"}, {"tool": "Edit", "detail": "a.md"}]}])


def _until(ws, pred, limit=300):
    seen = []
    for _ in range(limit):
        f = ws.receive_json()
        v2_valid("ServerFrame", f)
        seen.append(f)
        if pred(f):
            return f, seen
    raise AssertionError([f["type"] for f in seen])


def test_activity_and_deltas_come_live_and_the_stored_message_replaces_the_deltas(h, monkeypatch) -> None:
    _run(h, monkeypatch)
    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as ws:
        ws.receive_json()
        _until(ws, lambda f: f["type"] == "caught_up")
        cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "fund?"}
                     ).json()["conversation"]["id"]
        reply, seen = _until(ws, lambda f: f["type"] == "message" and f["message"]["role"] == "agent")
    activity = [f for f in seen if f["type"] == "activity"]
    deltas = [f for f in seen if f["type"] == "reply_delta"]
    assert [i["tool"] for f in activity for i in f["items"]] == ["Read", "Edit"]
    assert "".join(d["text"] for d in deltas) == reply["message"]["text"] == "The blue one is cheaper."
    turn = reply["message"]["turn_id"]
    assert {f["turn_id"] for f in activity + deltas} == {turn}
    messages = h.get(f"/conversations/{cid}/messages").json()["messages"]
    notice = [m for m in messages if m["kind"] == "activity"]
    assert len(notice) == 1 and notice[0]["turn_id"] == turn and "-#" not in notice[0]["text"]
    assert [i["tool"] for i in notice[0]["activity"]["items"]] == ["Read", "Edit"]
    assert [m["text"] for m in messages if m["role"] == "agent"] == ["The blue one is cheaper."]


def test_the_activity_row_holds_its_items_and_a_plain_summary(h, monkeypatch) -> None:
    _run(h, monkeypatch)
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "fund?"}
                 ).json()["conversation"]["id"]
    deadline = time.monotonic() + 5
    while h.get(f"/conversations/{cid}").json()["run"] != "idle" or not any(
            m["role"] == "agent" for m in h.get(f"/conversations/{cid}/messages").json()["messages"]):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    [row] = [m for m in h.store.messages.list_for_client(cid) if m.notice == "activity"]
    v2 = [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["kind"] == "activity"]
    assert "-#" not in row.shown and row.shown == v2[0]["text"] == v2[0]["activity"]["summary"]


def test_a_late_socket_gets_one_reset_frame_per_running_turn(h, monkeypatch) -> None:
    _run(h, monkeypatch, run_s=2.0)
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "slow"}
                 ).json()["conversation"]["id"]
    deadline = time.monotonic() + 5
    while cid not in h.app.v2.live_turns or not h.app.v2.live_turns[cid].items:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as ws:
        ws.receive_json()
        ws.receive_json()  # caught_up
        reset = ws.receive_json()
    assert reset["type"] == "activity" and reset["reset"] is True and reset["conversation_id"] == cid
    assert [i["tool"] for i in reset["items"]] == ["Read", "Edit"]
    h.post(f"/conversations/{cid}/interrupt")


def test_a_tool_call_is_described_in_fields_without_markup(tmp_path) -> None:
    """The core's description of a call has no icon and no subtext: each client draws it."""
    from claude_assistant.turn_events import DETAIL_CHARS, ToolInfo, tool_info

    assert tool_info("Edit", {"file_path": f"{tmp_path}/a.py"}, tmp_path) == ToolInfo("Edit", None, "Edit", "a.py", True)
    assert tool_info("mcp__hass__get_state", {"entity_id": "light.desk"}) == ToolInfo(
        "get_state", "hass", "hass.get_state", "light.desk", False)
    long = tool_info("Bash", {"command": "echo `date`\n" + "x" * 200})
    assert long.detail == "echo 'date' " + "x" * 200  # the whole command, so an expanded step shows all of it
    huge = tool_info("Bash", {"command": "x" * (DETAIL_CHARS + 10)})
    assert len(huge.detail) == DETAIL_CHARS and huge.detail.endswith("\N{HORIZONTAL ELLIPSIS}")
    assert tool_info("TodoWrite", {"todos": []}).detail == ""


def test_activity_in_a_child_topic_is_relative_to_its_own_folder(tmp_path, monkeypatch) -> None:
    """In the topics layout a child topic's folder is a sibling of its parent's: the stored items show paths
    relative to the conversation's own topic folder."""
    h = V2Harness(tmp_path, monkeypatch)
    try:
        child = h.post("/topics", {"parent_id": h.topic("main"), "title": "Trips"}).json()["id"]
        layout = h.app.core.runtime.layout
        folder, parent = layout.folder_path(child).absolute(), layout.folder_path(h.topic("main")).absolute()
        assert folder.parent == parent.parent and folder != parent  # siblings under workspace/topics/
        h.scripts.set(None, [{"outcome": "reply", "run_s": 0.3, "text": "Booked.", "activity": [
            {"tool": "Read", "detail": f"{folder}/notes/lisbon.md"}, {"tool": "Edit", "detail": f"{parent}/TOPIC.md"}]}])
        cid = h.post("/conversations", {"topic_id": child, "client_id": str(uuid.uuid4()), "text": "book it"}
                     ).json()["conversation"]["id"]
        deadline = time.monotonic() + 5
        while not any(m["role"] == "agent" for m in h.get(f"/conversations/{cid}/messages").json()["messages"]):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert h.store.conversations.get(cid).topic_id == child
        # The child's own file is relative to its folder; the parent's, outside it, keeps its (shortened) full path.
        [stored] = [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["kind"] == "activity"]
        read, edit = (i["detail"] for i in stored["activity"]["items"])
        assert read == "notes/lisbon.md" and edit.startswith("/") and edit != "TOPIC.md"
    finally:
        h.close()


def test_without_a_topic_folder_no_path_is_shortened(h, monkeypatch) -> None:
    monkeypatch.setattr(h.app, "_topic_folder", lambda conversation_id: None)
    h.scripts.set(None, [{"outcome": "reply", "run_s": 0.3, "text": "ok",
                          "activity": [{"tool": "Edit", "detail": "/somewhere/a.md"}]}])
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "go"}
                 ).json()["conversation"]["id"]
    deadline = time.monotonic() + 5
    while not any(m["role"] == "agent" for m in h.get(f"/conversations/{cid}/messages").json()["messages"]):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    [stored] = [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["kind"] == "activity"]
    assert [i["detail"] for i in stored["activity"]["items"]] == ["/somewhere/a.md"]


def test_a_step_reaches_the_socket_before_the_text_written_after_it() -> None:
    """2.7: a frame that adds items ends the live text, so items are never sent after a later reply_delta."""
    from claude_assistant.app_activity import LiveTurn
    from claude_assistant.turn_events import Narration, TextDelta, ToolUse

    class Hub:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        def ephemeral(self, frame: dict) -> None:
            self.frames.append(frame)

    hub = Hub()
    live = LiveTurn(hub, "c_1")
    live.turn(7)
    for event in (TextDelta("Checking the notes."), Narration("Checking the notes."), ToolUse("Read", {"file_path": "a.md"}),
                  TextDelta("\n\n"), TextDelta("The blue one.")):
        live.show(event)
    live.close()
    shape = [(f["type"], f.get("text") or [i["kind"] for i in f["items"]]) for f in hub.frames]
    assert shape == [("reply_delta", "Checking the notes."), ("activity", ["narration", "tool"]),
                     ("reply_delta", "\n\n"), ("reply_delta", "The blue one.")]
    for frame in hub.frames:
        v2_valid("ServerFrame", frame)


def test_frames_name_the_call_under_way_not_the_last_one_made() -> None:
    """2.48: calls made together run one after another; the last one listed may only be waiting (2026-12-27: a schedules
    call looked stuck for 74 s behind a slow script)."""
    from claude_assistant.app_activity import LiveTurn
    from claude_assistant.turn_events import ToolDone, ToolUse

    frames: list[dict] = []
    live = LiveTurn(type("Hub", (), {"ephemeral": staticmethod(frames.append)})(), "c_1")
    live.turn(7)
    live.show(ToolUse("mcp__sandbox__run", {"command": "sleep 70"}, id="t1"))
    live.show(ToolUse("mcp__schedules__list_schedules", {}, id="t2"))
    live.flush()
    assert frames[-1]["running"] == ["a_1", "a_2"]
    live.show(ToolDone("t1"))
    live.flush()
    assert (frames[-1]["items"], frames[-1]["running"]) == ([], ["a_2"])
    assert live.reset_frame()["running"] == ["a_2"]
    live.show(ToolDone("t2"))
    live.show(ToolDone("unknown"))
    live.flush()
    live.flush()
    assert frames[-1]["running"] == [] and len(frames) == 3
    # A subagent's call is what runs, not the call that started the subagent.
    live.show(ToolUse("Agent", {}, id="t3"))
    live.show(ToolUse("Grep", {"pattern": "x"}, True, id="t4"))
    live.flush()
    assert frames[-1]["running"] == ["a_4", "a_3"]
    for frame in frames:
        v2_valid("ServerFrame", frame)


def test_a_remote_workspace_call_is_drawn_as_the_builtin_it_mirrors_on_its_workspace() -> None:
    """remote-workspace tools look like Bash, Read, Edit… with the workspace they run on, not as MCP calls."""
    from claude_assistant.turn_events import ToolInfo, tool_info

    assert tool_info("mcp__remote-workspace__exec", {"workspace": "deploy", "command": "docker ps\n-a"}) == ToolInfo(
        "Bash", None, "Bash", "docker ps -a", False, "deploy")
    assert tool_info("mcp__remote-workspace__exec", {"target": "mac", "command": "ls"}).remote == "mac"
    edit = tool_info("mcp__remote-workspace__edit_file", {"workspace": "ha", "path": "configuration.yaml"})
    assert (edit.label, edit.detail, edit.changing, edit.remote) == ("Edit", "configuration.yaml", True, "ha")
    assert tool_info("mcp__remote-workspace__edit_file", {"workspace": "ha", "files": [{}, {}]}).detail == "2 files"
    assert tool_info("mcp__remote-workspace__search_files", {"workspace": "w", "pattern": "TODO"}).label == "Grep"
    opened = tool_info("mcp__remote-workspace__open_workspace", {"target": "homelab", "root": "/srv", "name": "w"})
    assert (opened.label, opened.detail, opened.remote) == ("Connect", "/srv", "homelab")
    # A tool it doesn't know yet keeps its own name; one with no workspace is still remote.
    new = tool_info("mcp__remote-workspace__tail_log", {"workspace": "w", "unit": "claub"})
    assert (new.label, new.detail, new.remote, new.server) == ("tail_log", "claub", "w", None)
    assert tool_info("mcp__remote-workspace__list_workspaces", {}).remote == "remote"
    # Any other server, and the same tool names elsewhere, stay as they were.
    other = tool_info("mcp__sandbox__exec", {"command": "ls"})
    assert (other.server, other.label, other.remote) == ("sandbox", "sandbox.exec", None)
    item = activity_item(1, "mcp__remote-workspace__read_file", {"workspace": "w", "path": "a.md"}, False)
    assert (item["tool"], item["server"], item["remote"]) == ("Read", None, "w")
    v2_valid("ActivityItem", item)
    assert "remote" not in activity_item(2, "Read", {"file_path": "/a"}, False)


def test_discord_names_the_workspace_of_a_remote_call() -> None:
    from claude_assistant.discord.activity import describe_tool_call

    call = describe_tool_call("mcp__remote-workspace__exec", {"workspace": "deploy", "command": "ls"})
    assert call.head == "-# \N{PERSONAL COMPUTER} Bash on deploy" and call.preview == "ls"


def test_a_part_of_the_reply_is_a_step_while_the_turn_runs_and_not_after() -> None:
    """The turn goes on with a message steered in after its last call: what it wrote is drawn before that message, and
    the stored reply has it, so the activity kept does not."""
    from claude_assistant.app_activity import LiveTurn
    from claude_assistant.turn_events import ReplyPart, TextDelta, ToolUse

    frames = []
    live = LiveTurn(type("Hub", (), {"ephemeral": staticmethod(frames.append)}), "c_1")
    live.turn(1)
    live.show(ToolUse("Read", {"file_path": "/a.md"}))
    live.show(TextDelta("First answer."))
    live.show(ReplyPart("First answer.\n[FILE:/x.png]"))
    assert [(i["kind"], i["text"]) for i in frames[-1]["items"]] == [("narration", "First answer.")]
    live.show(TextDelta("Second."))
    assert frames[-1]["text"] == "Second."
    # A turn that failed stores no reply, so its steps keep the text.
    assert [i["kind"] for i in json.loads(live.close(replied=False))["items"]] == ["tool", "narration"]
    assert [i["kind"] for i in json.loads(live.close())["items"]] == ["tool"]


def test_an_acp_answer_before_a_tool_call_stays_in_the_reply() -> None:
    from unittest.mock import Mock

    from claude_assistant.acp_client import AcpUpdate
    from claude_assistant.acp_process import _AcpTurn
    from claude_assistant.turn_events import Narration, ReplyPart

    def text(t):
        return AcpUpdate("session/update", {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": t}}})

    def tool(i):
        return AcpUpdate("session/update", {"update": {
            "sessionUpdate": "tool_call", "toolCallId": i, "title": "ls", "status": "completed",
            "rawInput": {"command": "ls"}}})

    answer = ("Set DNS 1 on the router. " * 40).strip()
    events = []
    turn = _AcpTurn(Mock(), events.append)
    for update in (text("Looking."), tool("1"), text(answer), tool("2"), text("Noted.")):
        turn.feed(update)
    result = turn.finish()
    assert result.reply == f"{answer}\n\nNoted."
    assert result.narration == ("Looking.",)
    assert result.text == f"Looking.\n\n{answer}\n\nNoted."
    assert [e for e in events if isinstance(e, (Narration, ReplyPart))] == [Narration("Looking."), ReplyPart(answer)]


@pytest.mark.asyncio
async def test_compaction_status_replays_and_leaves_a_step():
    from unittest.mock import Mock
    from claude_assistant.app_activity import LiveTurn
    from claude_assistant.turn_events import Compaction

    live = LiveTurn(Mock(), "c_1")
    live.turn(1)
    live.show(Compaction("in_progress"))
    assert live.status_frame()["status"] == "Compacting context…"
    live.show(Compaction("completed"))
    assert live.status_frame()["status"] is None
    assert "Context compacted" in live.close()


@pytest.mark.asyncio
async def test_acp_thought_and_automatic_compaction():
    from unittest.mock import Mock
    from claude_assistant.acp_client import AcpUpdate
    from claude_assistant.acp_process import _AcpTurn
    from claude_assistant.app_activity import LiveTurn

    live = LiveTurn(Mock(), "c_1")
    live.turn(1)
    turn = _AcpTurn(Mock(), live.show)

    def update(kind, **values):
        turn.feed(AcpUpdate("session/update", {"update": {"sessionUpdate": kind, **values}}))

    update("agent_thought_chunk", content={"type": "text", "text": "private"})
    assert live.status_frame()["status"] == "Thinking…"
    update("compaction_update", status="in_progress")
    assert live.status_frame()["status"] == "Compacting context…"
    update("compaction_update", status="completed")
    assert live.status_frame()["status"] is None
    assert live.items[-1]["compaction"] == "completed"
    assert "private" not in live.close()


def test_tool_description_is_separate_from_the_original_command():
    from claude_assistant.acp_client import AcpUpdate
    from claude_assistant.acp_process import _AcpTurn
    from claude_assistant.steps import Steps

    command = "echo `date`\n" + "x" * 4100
    item = activity_item(1, "Bash", {"description": "Check the date", "command": command}, False)
    assert item["description"] == "Check the date" and item["detail"] == command
    v2_valid("ActivityItem", item)
    steps = Steps()
    turn = _AcpTurn(None, steps.show)
    turn.feed(AcpUpdate("session/update", {"update": {
        "sessionUpdate": "tool_call", "toolCallId": "t", "kind": "execute", "name": "exec_command",
        "title": "Run the tests", "rawInput": {"cwd": "/work", "command": "pytest -q"},
    }}))
    assert steps.items[0]["description"] == "Run the tests"
    assert steps.items[0]["detail"] == "pytest -q"
    assert "description" not in activity_item(2, "Bash", {"command": "pwd"}, False)


def test_tool_descriptions_apply_to_files_and_mcp_too():
    read = activity_item(1, "Read", {"description": "Review notes", "file_path": "/work/notes.md"}, False)
    assert (read["description"], read["detail"]) == ("Review notes", "/work/notes.md")
    search = activity_item(2, "mcp__docs__search", {"description": "Look up polling", "query": "poll"}, False)
    assert (search["description"], search["detail"]) == ("Look up polling", "poll")
    agy_cmd = activity_item(3, "run_command", {"CommandLine": "git status", "toolSummary": "Check git status"}, False)
    assert (agy_cmd["description"], agy_cmd["detail"]) == ("Check git status", "git status")
    agy_mcp = activity_item(4, "mcp__memory__search", {"toolSummary": "Search memory", "query": "deploy"}, False)
    assert (agy_mcp["description"], agy_mcp["detail"]) == ("Search memory", "deploy")
    assert "description" not in activity_item(5, "Read", {"description": "  ", "file_path": "a"}, False)
