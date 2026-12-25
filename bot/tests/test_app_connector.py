"""The app connector: the Connector methods the core calls, its turns, pushes and lifecycle.

Protocol v2's routes have their own tests (test_app_v2_*.py); here they are
only the way in. Everything async runs on the test client's portal loop
(``run``), the loop the endpoints and their background turns run on. Turns
are a fake ``run_conversation_turn``, push is a ``FakePush``, and titles
are a fixed string: nothing starts a CLI or reaches FCM.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import struct
import threading
import time
import uuid
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from claude_assistant import app_connector as app_module
from claude_assistant import notifications as notifications_module
from claude_assistant.app_connector import SPOKEN_SUFFIX, AppConnector
from claude_assistant.attachments import SavedFile, footer_for
from claude_assistant.connector import Connector, Notice, Request, TurnOutcome
from claude_assistant.push import NoPush
from claude_assistant.reach import Step
from claude_assistant.turn_events import TextDelta, ToolUse
from tests.fakes import V2Harness, linked, make_topics


class FakeTurns:
    """Stands in for ``ClaubCore.run_conversation_turn``: records each call and returns ``outcome``.

    ``steer`` makes every call join the running turn. While ``waiting`` is
    set, a turn waits for the agent (before ``on_start``); while ``hold`` is
    set, a started turn keeps running. A started turn reports each of
    ``tools`` (name, input) as a tool-call event, a moment apart, then
    each of ``deltas`` as a text event, ``delta_gap`` seconds apart.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.outcome = TurnOutcome(status="replied", text="hello", raw="hello")
        self.steer = False
        self.waiting = threading.Event()
        self.hold = threading.Event()
        self.tools: list[tuple[str, dict]] = []
        self.deltas: list[str] = []
        self.delta_gap = 0.02

    async def __call__(self, agent, conv, content, *, kind, steerable, said=None, label=None,
                       on_steer=None, on_start=None, on_event=None, **kwargs) -> TurnOutcome:
        self.calls.append({"agent": agent, "conv": conv, "content": content, "kind": kind,
                           "steerable": steerable, "said": said, "label": label})
        if on_steer is not None:
            on_steer(self.steer)
        if self.steer:
            return TurnOutcome(status="steered")
        while self.waiting.is_set():
            await asyncio.sleep(0.01)
        if on_start is not None:
            on_start()
        for name, tool_input in self.tools:
            if on_event is not None:
                on_event(ToolUse(name, tool_input))
            await asyncio.sleep(0.05)
        while self.hold.is_set():
            await asyncio.sleep(0.01)
        for delta in self.deltas:
            if on_event is not None:
                on_event(TextDelta(delta))
            await asyncio.sleep(self.delta_gap)
        return self.outcome


def eventually(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


class Harness(V2Harness):
    """``V2Harness`` with its turns a ``FakeTurns`` (``turns``)."""

    def __init__(self, tmp_path: Path, monkeypatch, push=None, **kwargs) -> None:
        super().__init__(tmp_path, monkeypatch, **kwargs)
        if push is not None:
            self.app.push = self.push = push
        self.attachments_dir = tmp_path / "attachments"
        self.turns = FakeTurns()
        monkeypatch.setattr(self.core, "run_conversation_turn", self.turns)
        self.titles: list[str] = []

        async def title(source, model, providers):
            self.titles.append(source)
            return "Drill pick"

        monkeypatch.setattr(app_module, "generate_title", title)

    def register(self, device_id: str = "dev-1", token: str = "tok-1") -> None:
        """A phone that can ring."""
        self.store.devices.register(device_id, kind="fcm", target=token, name="S24",
                                    capabilities=["calls", "silent_push"])

    def send(self, text: str = "hi", **extra) -> str:
        """Start a conversation in main with *text* (protocol v2); returns its id."""
        r = self.post("/conversations", {"topic_id": self.topic(), "client_id": str(uuid.uuid4()), "text": text,
                                         **extra})
        assert r.status_code == 201, r.text
        return r.json()["conversation"]["id"]

    def follow_up(self, cid: str, text: str, **extra):
        return self.post(f"/conversations/{cid}/messages", {"client_id": str(uuid.uuid4()), "text": text, **extra})

    def open(self, text: str = "hi", kind: str = "heartbeat") -> str:
        """A conversation the core started for main, posted in the app; returns its id."""
        conversation_id = self.core.runtime.new_conversation("main", kind)
        assert self.run(
            self.app.post_new_conversation, "main", conversation_id, text, kind=kind, title_source=text,
        ) == conversation_id
        return conversation_id

    def shown(self, cid: str) -> list:
        """The conversation's shown messages in the order they were stored (a send's seq moves when it is
        admitted, which a fake turn does after its reply)."""
        return sorted(self.store.messages.list_for_client(cid), key=lambda m: m.id)

    def messages(self, cid: str) -> list[tuple[str, str | None]]:
        return [(m.role, m.shown) for m in self.shown(cid)]

    def bodies(self) -> list[str]:
        return [d["body"] for _, d, _ in self.push.sent if d["type"] == "message"]

    def close(self) -> None:
        self.turns.waiting.clear()
        self.turns.hold.clear()
        super().close()


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


# --- Turns ---


def test_a_turn_runs_in_the_conversation_and_its_reply_is_pushed(h) -> None:
    h.register()
    cid = h.send("Which drill?")
    eventually(lambda: len(h.messages(cid)) == 2)
    assert h.messages(cid) == [("user", "Which drill?"), ("agent", "hello")]
    call = h.turns.calls[0]
    assert (call["conv"], call["kind"], call["steerable"], call["content"]) == (cid, "chat", True, "Which drill?")
    # The reply pushed once; the user's own message did not.
    eventually(lambda: h.bodies() == ["hello"])
    assert h.titles == ["Which drill?"]


def test_failed_turn_is_a_notice_and_is_pushed(h) -> None:
    h.register()
    h.turns.outcome = TurnOutcome(status="failed", text="Agent stalled: boom")
    cid = h.send()
    eventually(lambda: len(h.messages(cid)) == 2)
    assert h.messages(cid)[1] == ("notice", "Agent stalled: boom")
    assert h.shown(cid)[-1].notice == "failure"
    eventually(lambda: h.bodies() == ["Agent stalled: boom"])  # a failed turn needs Alan


def test_a_turn_that_crashes_leaves_a_failure_notice(h, monkeypatch) -> None:
    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(h.core, "run_conversation_turn", broken)
    cid = h.send()
    eventually(lambda: len(h.messages(cid)) == 2)
    assert h.messages(cid)[1] == ("notice", "Agent stalled: the turn could not run. Check the Claub logs.")


def test_stop_ends_the_running_turn_without_a_failure_notice(h, monkeypatch) -> None:
    stopped: list[str] = []
    h.turns.hold.set()
    cid = h.send("long job")
    eventually(lambda: cid in h.app._running)

    async def stop_conversation(conv):
        stopped.append(conv)
        h.turns.outcome = TurnOutcome(status="failed", text="Agent stalled: process stopped")
        h.turns.hold.clear()
        return True

    monkeypatch.setattr(h.core.runtime, "stop_conversation", stop_conversation)
    assert h.run(h.app.interrupt, cid) is True
    assert stopped == [cid]
    eventually(lambda: cid not in h.app._running)
    time.sleep(0.05)
    assert h.messages(cid) == [("user", "long job")]


def test_stop_leaves_another_conversations_turn_alone(h, monkeypatch) -> None:
    h.turns.hold.set()
    running = h.send()
    eventually(lambda: running in h.app._running)
    idle = h.store.conversations.create(h.topic(), "chat", link=("app", None)).id
    stopped: list[str] = []

    async def stop_conversation(conv):
        stopped.append(conv)
        return True

    monkeypatch.setattr(h.core.runtime, "stop_conversation", stop_conversation)
    assert h.run(h.app.interrupt, idle) is False
    assert stopped == []
    h.turns.hold.clear()
    eventually(lambda: h.messages(running)[-1] == ("agent", "hello"))


def test_stop_with_nothing_running_leaves_no_stale_flag(h, monkeypatch) -> None:
    cid = h.send()
    eventually(lambda: len(h.messages(cid)) == 2 and cid not in h.app._running)
    stopped: list[str] = []

    async def stop_conversation(conv):
        stopped.append(conv)
        return True

    monkeypatch.setattr(h.core.runtime, "stop_conversation", stop_conversation)
    assert h.run(h.app.interrupt, cid) is False
    assert stopped == []  # the turn had ended: nothing to stop
    # The next turn here that fails is a failure, not a stop.
    h.turns.outcome = TurnOutcome(status="failed", text="Agent stalled: boom")
    h.follow_up(cid, "again")
    eventually(lambda: h.messages(cid)[-1] == ("notice", "Agent stalled: boom"))


def test_a_turns_activity_is_kept_as_a_notice_before_its_reply(h) -> None:
    h.register()
    h.turns.tools = [("Read", {"file_path": "notes.md"})]
    cid = h.send("Which drill?")
    eventually(lambda: len(h.messages(cid)) == 3)
    assert [role for role, _ in h.messages(cid)] == ["user", "notice", "agent"]
    notice = h.shown(cid)[1]
    assert notice.notice == "activity" and notice.activity
    eventually(lambda: h.bodies() == ["hello"])  # the activity is never pushed
    h.turns.tools = []
    h.follow_up(cid, "Thanks")
    eventually(lambda: len(h.messages(cid)) == 5)
    assert [role for role, _ in h.messages(cid)][3:] == ["user", "agent"]  # no activity, no notice


# --- Uploads and files ---


def _upload(h, name: str, data: bytes, mime: str):
    return h.client.post("/app/v2/uploads", headers=h.headers, files={"file": (name, data, mime)})


def test_upload_then_attach_adds_footer(h) -> None:
    att = _upload(h, "receipt.pdf", b"%PDF-1.4 data", "application/pdf").json()
    cid = h.send("Check this", attachments=[att["id"]])
    eventually(lambda: len(h.turns.calls) == 1)
    saved = h.attachments_dir / "main" / att["id"] / "receipt.pdf"
    assert saved.read_bytes() == b"%PDF-1.4 data"
    assert h.turns.calls[0]["content"] == "Check this" + footer_for([SavedFile(saved, "application/pdf", 13)])
    user = h.shown(cid)[0]
    assert user.shown == "Check this" and [a.id for a in user.attachments] == [att["id"]]

    # Attachments alone are a message too.
    second = _upload(h, "a.txt", b"x", "text/plain").json()
    h.send("", attachments=[second["id"]])
    eventually(lambda: len(h.turns.calls) == 2)
    assert h.turns.calls[1]["content"].startswith("[Attachments")


def test_a_message_takes_many_attachments(h) -> None:
    ids = [_upload(h, f"{i}.txt", b"x", "text/plain").json()["id"] for i in range(30)]
    h.send("All of these", attachments=ids)
    eventually(lambda: len(h.turns.calls) == 1)
    assert h.turns.calls[0]["content"].count("(text/plain, 1 B)") == 30


def test_upload_limits(h, monkeypatch) -> None:
    # Above Starlette's 1 MiB form-field limit, which does not apply to files.
    big = _upload(h, "scan.png", b"x" * (3 * 1024 * 1024), "image/png")
    assert big.status_code == 201 and big.json()["size"] == 3 * 1024 * 1024
    monkeypatch.setattr(app_module, "MAX_UPLOAD_BYTES", 10)
    monkeypatch.setattr(app_module, "MAX_MESSAGE_BYTES", 15)
    r = _upload(h, "big.bin", b"x" * 11, "application/octet-stream")
    assert r.status_code == 413 and r.json()["error"] == "too_large"
    a = _upload(h, "a.bin", b"x" * 8, "application/octet-stream").json()
    b = _upload(h, "b.bin", b"x" * 8, "application/octet-stream").json()
    r = h.post("/conversations", {"topic_id": h.topic(), "client_id": "c1", "text": "hi",
                                  "attachments": [a["id"], b["id"]]})
    assert r.status_code == 413
    assert h.client.post("/app/v2/uploads", headers=h.headers, data={"other": "x"}).status_code == 400

    # A chunked body has no declared length to check: 411.
    chunked = h.client.post("/app/v2/uploads", content=iter([b"--x\r\n", b"data"]),
                            headers={**h.headers, "Content-Type": "multipart/form-data; boundary=x"})
    assert chunked.status_code == 411 and chunked.json()["error"] == "length_required"
    assert _upload(h, "a" * 300 + ".txt", b"x", "text/plain").status_code == 400

    monkeypatch.setattr(app_module, "MAX_MESSAGE_BYTES", 10 ** 6)
    monkeypatch.setattr(app_module, "MAX_MESSAGE_FILES", 8)
    ids = [_upload(h, f"{i}.txt", b"x", "text/plain").json()["id"] for i in range(9)]
    r = h.post("/conversations", {"topic_id": h.topic(), "client_id": "c2", "text": "hi", "attachments": ids})
    assert r.status_code == 413
    r = h.post("/conversations", {"topic_id": h.topic(), "client_id": "c3", "text": "hi", "attachments": ids[:8]})
    assert r.status_code == 201


def test_agent_file_becomes_attachment(h) -> None:
    report = h.core.runtime.layout.agent_dir("main") / "report.csv"
    report.write_text("a,b\n1,2\n")
    h.turns.outcome = TurnOutcome(status="replied", text="Here it is.", files=(report,),
                                  raw=f"Here it is.\n[FILE:{report}]")
    cid = h.send("report?")
    eventually(lambda: len(h.messages(cid)) == 2)
    reply = h.shown(cid)[1]
    assert reply.shown == "Here it is."
    assert [(a.name, a.mime, a.size) for a in reply.attachments] == [("report.csv", "text/csv", 8)]
    assert h.get(f"/attachments/{reply.attachments[0].id}").content == b"a,b\n1,2\n"


def test_a_reply_summary_is_kept_apart_from_its_report_and_pushed(h) -> None:
    h.register()
    text = "[SUMMARY]Done; deployed.[/SUMMARY]\n## Details\nAll of it."
    h.turns.outcome = TurnOutcome(status="replied", text=text, raw=text)
    cid = h.send("build it")
    eventually(lambda: len(h.messages(cid)) == 2)
    reply = h.shown(cid)[1]
    assert (reply.summary, reply.shown) == ("Done; deployed.", "## Details\nAll of it.")
    [wire] = [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["role"] == "agent"]
    assert (wire["summary"], wire["text"]) == ("Done; deployed.", "## Details\nAll of it.")
    eventually(lambda: any(d["type"] == "message" for _, d, _ in h.push.sent))
    assert [d["body"] for _, d, _ in h.push.sent if d["type"] == "message"] == ["Done; deployed."]


def test_a_reply_without_a_summary_has_none(h) -> None:
    h.turns.outcome = TurnOutcome(status="replied", text="Noon.", raw="Noon.")
    cid = h.send("time?")
    eventually(lambda: len(h.messages(cid)) == 2)
    assert h.shown(cid)[1].summary is None
    assert [m["summary"] for m in h.get(f"/conversations/{cid}/messages").json()["messages"]] == [None, None]


# --- Reminders and devices ---


def test_reply_to_reminder_marks_replied(h) -> None:
    h.register()
    r = h.run(h.core.reach_engine.reach_user, "main", "Unload the dishwasher?", step=Step.BUBBLE, reminder=True, top_step=None)
    assert h.core.owner(r.conversation_id) is h.app
    # The message that carries the reminder says so, and pushes as the reminder, not as a message.
    [message] = h.store.messages.list_for_client(r.conversation_id)
    assert (message.role, message.shown, message.reminder_id) == ("agent", "Unload the dishwasher?", r.id)
    eventually(lambda: [d["type"] for _, d, _ in h.push.sent] == ["reminder"])
    assert h.push.sent[0][1]["conversation_id"] == r.conversation_id
    assert h.store.conversations.get(r.conversation_id).origin == "reminder"

    assert h.follow_up(r.conversation_id, "Done already").status_code == 201
    eventually(lambda: h.reach.get(r.id).state == "replied")
    assert [o.event for o in h.reach.get(r.id).outcomes][-1] == "replied"
    eventually(lambda: {"type": "cancel", "reminder_id": r.id} in [d for _, d, _ in h.push.sent])


def test_device_register_makes_outreach_ready(h) -> None:
    assert not h.app.outreach_ready() and h.core.outreach is h.discord
    h.register()
    assert h.app.outreach_ready() and h.core.outreach is h.app
    h.store.devices.remove("dev-1")
    assert not h.app.outreach_ready() and h.core.outreach is h.discord
    # A device that cannot ring is not enough.
    h.store.devices.register("tab", kind="fcm", target="tok-t", name="Tablet", capabilities=["silent_push"])
    assert not h.app.outreach_ready()


def test_outreach_needs_fcm_credentials(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch, push=NoPush())
    try:
        h.register()
        assert not h.app.outreach_ready() and h.core.outreach is h.discord
    finally:
        h.close()


# --- Connector methods ---


def test_connector_methods_take_the_protocols_parameters() -> None:
    methods = [n for n, v in vars(Connector).items() if inspect.isfunction(v) and not n.startswith("_")]
    for name in methods:
        expected = inspect.signature(getattr(Connector, name)).parameters
        actual = inspect.signature(getattr(AppConnector, name)).parameters
        assert [(p.name, p.kind) for p in actual.values()] == [(p.name, p.kind) for p in expected.values()], name


def test_ownership_and_reachable(h) -> None:
    """The app owns the conversations linked to it, by their own core ids."""
    assert h.app.name == "app"
    in_app = h.open()
    assert in_app.startswith("c_") and h.store.conversations.external_id(in_app, "app") == in_app
    assert h.core.owner(in_app) is h.app
    assert h.core.owner(linked(h.store, "main", "discord", "12345")) is h.discord
    assert h.app.reachable("main") and not h.app.reachable("nobody") and not h.app.reachable("inbox")


def test_run_request_shows_a_voice_request_as_the_users_and_pushes_the_reply(h) -> None:
    h.register()
    opened: list[str] = []
    voice = Request(shown="\N{MICROPHONE} **Request from the voice call:**\nnote", prompt="[voice] note",
                    label="voice request", kind="voice", said="note", steerable=True, title_source="note")
    assert h.run(h.app.run_request, "main", voice, on_conversation=opened.append) == "hello"
    [cid] = opened
    assert h.core.owner(cid) is h.app
    assert h.messages(cid) == [("user", voice.shown), ("agent", "hello")]
    assert h.store.conversations.get(cid).origin == "voice"
    assert h.shown(cid)[0].said == "note"
    call = h.turns.calls[0]
    assert (call["content"], call["kind"], call["said"], call["label"]) == (
        "[voice] note", "voice", "note", "voice request")
    eventually(lambda: h.bodies() == ["hello"])

    # Continuing it; only the agent's own conversations.
    h.run(h.app.run_request, "main", voice, conversation_id=cid)
    assert h.messages(cid)[2] == ("user", voice.shown)
    with pytest.raises(ValueError):
        h.run(h.app.run_request, "research", voice, conversation_id=cid)

    h.turns.outcome = TurnOutcome(status="failed", text="Agent stalled on the voice request: x")
    assert h.run(h.app.run_request, "main", voice, conversation_id=cid) is None
    assert h.messages(cid)[-1] == ("notice", "Agent stalled on the voice request: x")


def test_post_new_conversation_links_and_titles(h) -> None:
    conversation = h.core.runtime.new_conversation("main", "schedule")
    h.core.runtime.record("main", conversation, "schedule", "user", "water the plants")
    assert h.run(h.app.post_new_conversation, "main", conversation, "Plants watered.",
                 kind="schedule", title_source="water the plants\n\nPlants watered.") == conversation
    assert h.core.owner(conversation) is h.app
    # Memory keeps what was said; the app shows what was posted.
    assert [m.said for m in h.store.messages.said_in(conversation)] == ["water the plants"]
    assert [(r, t) for r, t in h.messages(conversation) if t is not None] == [("agent", "Plants watered.")]
    assert h.store.conversations.get(conversation).origin == "schedule"
    eventually(lambda: h.store.conversations.get(conversation).title == "Drill pick")
    assert h.titles == ["water the plants\n\nPlants watered."]


def test_with_titles_off_a_conversation_keeps_the_title_cut_from_its_message(tmp_path, monkeypatch) -> None:
    """``titles.enabled: false``: no one-shot model call names a conversation."""
    h = Harness(tmp_path, monkeypatch, config={"titles_enabled": False})
    try:
        cid = h.open("water the plants on the balcony please")
        h.run(asyncio.sleep, 0.2)
        assert h.titles == []
        conversation = h.store.conversations.get(cid)
        assert conversation.title == "water the plants on the balcony please"
    finally:
        h.close()


def test_gemini_conversation_retitles_with_agy_triage_model(tmp_path, monkeypatch) -> None:
    """A new app conversation on a Gemini model requests its title from the fast agy triage model."""
    from claude_assistant.providers import AGY
    monkeypatch.delenv("CLAUB_SMALL_MODEL", raising=False)
    monkeypatch.setattr(AGY, "available", lambda: True)
    h = Harness(tmp_path, monkeypatch)
    seen: list[str | None] = []

    async def capture_title(source, model, providers):
        seen.append(model)
        return "Model Switching"

    monkeypatch.setattr(app_module, "generate_title", capture_title)
    try:
        cid = h.send("How does model switching work?", model_override="gemini-4-neon")
        eventually(lambda: h.store.conversations.get(cid).title == "Model Switching")
        assert seen == [AGY.triage_model]
    finally:
        h.close()


def test_post_note_and_has_conversation(h) -> None:
    h.register()
    cid = h.open()
    other = linked(h.store, "main", "discord", "12345")
    assert h.run(h.app.has_conversation, "main", cid)
    assert not h.run(h.app.has_conversation, "research", cid)
    assert not h.run(h.app.has_conversation, "main", other)
    assert not h.run(h.app.has_conversation, "main", "c_nosuch")
    assert h.run(h.app.post, "main", cid, "Debrief noted.")
    assert not h.run(h.app.post, "main", other, "x")
    assert h.run(h.app.note, "main", cid, Notice("compaction", "Compacted while idle", passing=True))
    assert not h.run(h.app.note, "main", other, Notice("note", "x"))
    assert h.messages(cid)[-2:] == [("agent", "Debrief noted."), ("notice", "Compacted while idle")]
    assert h.shown(cid)[-1].notice == "compaction"
    eventually(lambda: len(h.bodies()) == 2 and not h.app._pushes)
    assert sorted(h.bodies()) == ["Debrief noted.", "hi"]  # a note does not push


def test_notify_goes_to_the_latest_conversation(h) -> None:
    h.run(h.app.notify, "main", "Agent `main` died.")  # no conversation yet, and Discord shows it: dropped
    assert h.store.conversations.linked_to("app", limit=10) == []
    cid = h.open()
    h.run(h.app.notify, "main", "Agent `main` died.")
    assert h.messages(cid)[-1] == ("notice", "Agent `main` died.")
    assert h.shown(cid)[-1].notice == "failure"


def _quiet_now(h, monkeypatch, quiet: bool) -> None:
    from dataclasses import replace
    from datetime import datetime

    from claude_assistant.quiet_hours import QuietHours

    hour = datetime.now().hour
    start = hour if quiet else (hour + 2) % 24
    monkeypatch.setattr(h.core, "config", replace(h.core.config, quiet_hours=QuietHours(start=start, end=(start + 1) % 24)))


def test_core_alert_goes_to_the_app_with_a_push_and_to_discord(h, monkeypatch) -> None:
    _quiet_now(h, monkeypatch, quiet=False)
    h.register()
    h.run(h.core.alert, "Claub alan: scheduler is failing: boom")  # no app conversation yet: Discord only
    h.discord.alert.assert_awaited_once_with("main", "Claub alan: scheduler is failing: boom")
    assert h.store.conversations.linked_to("app", limit=10) == []

    cid = h.open()
    eventually(lambda: len(h.push.sent) == 1 and not h.app._pushes)
    h.run(h.core.alert, "Claub alan: backup is failing: disk full")
    assert h.messages(cid)[-1] == ("notice", "Claub alan: backup is failing: disk full")
    eventually(lambda: len(h.push.sent) == 2 and not h.app._pushes)
    assert h.push.sent[-1][1]["body"] == "Claub alan: backup is failing: disk full"
    assert h.discord.alert.await_count == 2


def test_an_alert_in_quiet_hours_is_stored_but_not_pushed(h, monkeypatch) -> None:
    h.register()
    cid = h.open()
    eventually(lambda: len(h.push.sent) == 1 and not h.app._pushes)
    _quiet_now(h, monkeypatch, quiet=True)
    h.run(h.core.alert, "Claub alan: backup is failing: disk full")
    assert h.messages(cid)[-1] == ("notice", "Claub alan: backup is failing: disk full")
    time.sleep(0.05)
    assert len(h.push.sent) == 1 and not h.app._pushes
    h.discord.alert.assert_awaited_once_with("main", "Claub alan: backup is failing: disk full")


def test_alerts_app_mode_skips_discord(h, monkeypatch) -> None:
    _quiet_now(h, monkeypatch, quiet=False)
    cid = h.open()
    monkeypatch.setattr(h.core, "alerts", "app")
    h.run(h.core.alert, "Claub alan: x is failing: y")
    assert h.messages(cid)[-1] == ("notice", "Claub alan: x is failing: y")
    h.discord.alert.assert_not_awaited()


def test_core_alert_reaches_discord_when_the_app_fails(h, monkeypatch) -> None:
    async def broken(agent, text):
        raise RuntimeError("db locked")

    monkeypatch.setattr(h.app, "alert", broken)
    h.run(h.core.alert, "Claub alan: x is failing: y")
    h.discord.alert.assert_awaited_once_with("main", "Claub alan: x is failing: y")


def test_deliver_reach_pushes_or_withdraws_and_never_acts(h, monkeypatch) -> None:
    h.register()

    async def no_actions(*args, **kwargs):
        raise AssertionError("deliver_reach must never call reminder_action (the reach lock is not re-entrant)")

    r = h.run(h.core.reach_engine.reach_user, "main", "Unload?", step=Step.NAG, reminder=True, top_step=None)
    monkeypatch.setattr(h.core.reach_engine, "reminder_action", no_actions)
    h.push.sent.clear()
    h.run(h.app.deliver_reach, "main", r)
    [(token, data, _)] = h.push.sent
    assert token == "tok-1"
    assert (data["type"], data["conversation_id"], data["reminder_id"], data["step"], data["body"]) == (
        "reminder", r.conversation_id, r.id, "nag", "Unload?")

    r.state = "done"
    h.run(h.app.deliver_reach, "main", r)
    assert h.push.sent[-1][:2] == ("tok-1", {"type": "cancel", "reminder_id": r.id})


# --- Push health ---


def test_unregistered_device_is_dropped_on_push(h) -> None:
    h.register()
    h.push.results["tok-1"] = "unregistered"
    assert h.open()
    eventually(lambda: h.store.devices.all() == [])


def _push_once(h: Harness, cid: str, text: str) -> None:
    before = len(h.push.sent)
    assert h.run(h.app.post, "main", cid, text)
    eventually(lambda: len(h.push.sent) == before + 1 and not h.app._pushes)


def test_failing_push_sends_outreach_to_discord_until_a_push_succeeds(h) -> None:
    h.register()
    cid = h.open()
    eventually(lambda: len(h.push.sent) == 1 and not h.app._pushes)
    h.push.results["tok-1"] = "error"
    _push_once(h, cid, "one")
    _push_once(h, cid, "two")
    assert h.app.outreach_ready() and h.core.outreach is h.app
    h.discord.notify.assert_not_awaited()

    # The third error in a row: outreach falls back to Discord, with one notice to the main agent's channel.
    _push_once(h, cid, "three")
    assert not h.app.outreach_ready() and h.core.outreach is h.discord
    eventually(lambda: h.discord.notify.await_count == 1)
    h.discord.notify.assert_awaited_once_with("main", notifications_module.PUSH_FAILING_NOTICE, failure=True)
    assert "failing" in notifications_module.PUSH_FAILING_NOTICE and "Discord" in notifications_module.PUSH_FAILING_NOTICE
    _push_once(h, cid, "four")
    _push_once(h, cid, "five")
    time.sleep(0.05)
    assert h.discord.notify.await_count == 1  # once per streak, not per error

    # One success recovers; a later streak notifies again.
    h.push.results["tok-1"] = "ok"
    _push_once(h, cid, "six")
    assert h.app.outreach_ready() and h.core.outreach is h.app
    h.push.results["tok-1"] = "error"
    for text in ("a", "b", "c"):
        _push_once(h, cid, text)
    assert not h.app.outreach_ready()
    eventually(lambda: h.discord.notify.await_count == 2)


def test_push_errors_need_to_be_consecutive_and_unregistered_is_not_one(h) -> None:
    h.register()

    async def record(*results: str) -> None:
        for result in results:
            h.app.notifications.record("fcm", result)

    h.run(record, "error", "error", "ok", "error", "error", "unregistered")
    assert h.app.outreach_ready()
    h.run(record, "error")
    assert not h.app.outreach_ready()
    eventually(lambda: h.discord.notify.await_count == 1)


def test_push_off_is_never_failing(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch, push=NoPush())
    try:
        h.register()

        async def record() -> None:
            for _ in range(5):
                h.app.notifications.record("fcm", "error")

        h.run(record)
        assert h.app.notifications.failing == set()
        h.discord.notify.assert_not_awaited()
    finally:
        h.close()


# --- Lifecycle ---


def test_close_lets_the_api_server_exit_gracefully(h, caplog) -> None:
    """uvicorn stops on its own within the grace, so its lifespan prints no CancelledError."""

    async def serve_then_close() -> tuple[bool, bool]:
        task = asyncio.create_task(h.app.run())
        for _ in range(500):
            if h.app._server is not None and h.app._server.started:
                break
            await asyncio.sleep(0.01)
        assert h.app._server.started
        await h.app.close()
        done_before_cancel = task.done()
        task.cancel()  # what the core does next; a no-op once run has returned
        await asyncio.gather(task, return_exceptions=True)
        return done_before_cancel, h.app._served.is_set()

    with caplog.at_level("DEBUG"):
        assert h.run(serve_then_close) == (True, True)
    assert "CancelledError" not in caplog.text


def test_run_sweeps_orphaned_uploads_then_serves(h, monkeypatch) -> None:
    swept: list[float] = []
    served: list[bool] = []
    monkeypatch.setattr(h.app.files, "sweep_orphans", lambda max_age_s: swept.append(max_age_s) or 0)

    async def serve(self, sockets=None):
        served.append(True)

    monkeypatch.setattr(app_module.uvicorn.Server, "serve", serve)
    h.run(h.app.run)
    assert swept == [7 * 86400] and served == [True]


def test_shutdown_with_a_hung_push_logs_it_and_closes_promptly(h, monkeypatch, caplog) -> None:
    h.register()

    class HungPush:
        async def send(self, token, data, *, ttl_s):
            await asyncio.Event().wait()

    h.app.push = HungPush()
    monkeypatch.setattr(app_module, "PUSH_GRACE_S", 0.1)
    cid = h.send()
    eventually(lambda: len(h.messages(cid)) == 2 and h.app._pushes)
    reply = h.shown(cid)[-1]
    started = time.monotonic()
    with caplog.at_level("WARNING", logger="claude_assistant.app_connector"):
        h.run(h.app.close)
    assert time.monotonic() - started < 1.5
    assert f"Push for message {reply.id} cancelled at shutdown" in caplog.text


def test_shutdown_lets_a_push_under_way_finish(h) -> None:
    h.register()
    sent: list[dict] = []

    class SlowPush:
        async def send(self, token, data, *, ttl_s):
            await asyncio.sleep(0.2)
            sent.append(data)
            return "ok"

    h.app.push = SlowPush()
    cid = h.send()
    eventually(lambda: len(h.messages(cid)) == 2)
    h.run(h.app.close)
    assert len(sent) == 1


def test_a_turn_does_not_wait_for_its_push(h) -> None:
    h.register()
    release = threading.Event()
    sent: list[dict] = []

    class SlowPush:
        async def send(self, token, data, *, ttl_s):
            while not release.is_set():
                await asyncio.sleep(0.01)
            sent.append(data)
            return "ok"

    h.app.push = SlowPush()
    cid = h.send()
    eventually(lambda: len(h.messages(cid)) == 2 and cid not in h.app._running)
    assert sent == [] and h.messages(cid)[-1] == ("agent", "hello")
    release.set()
    eventually(lambda: len(sent) == 1)


# --- Quick questions (the v2 /ask socket, with scripted turns; test_app_v2_ask.py has where they go) ---


class FakeVoiceServer:
    """flash-voice-server's STT and TTS streams, served on the app's loop.

    STT answers the first audio with a ``partial`` and ``stop`` with
    ``final`` ``transcript``, ``stt_delay`` seconds later. TTS renders 0.1 s
    of 24 kHz mono per text; with ``tts_hang`` it takes the text and never
    answers.
    """

    def __init__(self) -> None:
        self.transcript = "what time is it"
        self.partial = "what"
        self.stt_error = False
        self.stt_delay = 0.0
        self.tts_hang = False
        self.stt_query: dict = {}
        self.stt_bytes = 0
        self.stt_opened = 0
        self.spoken: list[str] = []
        self.tts_opened = 0
        self.tts_closed = 0
        self.tts_query: dict = {}
        self.url = ""
        self._runner = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/v1/stt/stream", self._stt)
        app.router.add_get("/v1/tts/stream", self._tts)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    async def _stt(self, request):
        self.stt_query = dict(request.query)
        self.stt_opened += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        heard = False
        async for message in ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                if not heard:
                    await ws.send_str(json.dumps({"type": "partial", "text": self.partial}))
                    heard = True
                self.stt_bytes += len(message.data)
            elif json.loads(message.data)["type"] == "stop":
                await asyncio.sleep(self.stt_delay)
                if self.stt_error:
                    await ws.send_str(json.dumps({"type": "error", "message": "model not loaded"}))
                else:
                    await ws.send_str(json.dumps({"type": "final", "text": self.transcript}))
                await ws.close()
        return ws

    async def _tts(self, request):
        self.tts_opened += 1
        self.tts_query = dict(request.query)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        try:
            async for message in ws:
                data = json.loads(message.data)
                if self.tts_hang:
                    continue
                if data["type"] == "text":
                    self.spoken.append(data["text"])
                    await ws.send_str(json.dumps({
                        "type": "sentence", "text": data["text"].strip(), "rate": 24000, "width": 2, "channels": 1,
                    }))
                    await ws.send_bytes(b"\x10\x00" * 2400)
                elif data["type"] == "end":
                    await ws.send_str(json.dumps({"type": "done"}))
                    await ws.close()
        finally:
            self.tts_closed += 1
        return ws


@pytest.fixture
def voice(h, monkeypatch):
    server = FakeVoiceServer()
    h.run(server.start)
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", server.url)
    yield server
    h.run(server.stop)


def _phone_speech(frames: int = 10) -> list[bytes]:
    """20 ms phone frames (16 kHz mono) of a loud 440 Hz tone."""
    return [
        struct.pack("<320h", *(int(8000 * math.sin(2 * math.pi * 440 * (f * 320 + i) / 16000)) for i in range(320)))
        for f in range(frames)
    ]


def _say(ws, frames: int = 10) -> None:
    for frame in _phone_speech(frames):
        ws.send_bytes(frame)
    ws.send_json({"type": "end"})


def _ask_frames(ws) -> list:
    """Everything Claub sends until it closes the socket: JSON frames as dicts, audio as its length."""
    frames = []
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return frames
        if message.get("bytes") is not None:
            frames.append(len(message["bytes"]))
        else:
            frames.append(json.loads(message["text"]))


def _asking(h):
    return h.client.websocket_connect(f"/app/v2/ask?topic={h.topic()}", headers=h.headers)


def _ask(h) -> list:
    with _asking(h) as ws:
        _say(ws)
        return _ask_frames(ws)


def _types(frames) -> list[str]:
    return [f["type"] for f in frames if isinstance(f, dict)]


def _quick_conversations(h) -> list:
    return h.store.conversations.linked_to("app", limit=10)


def test_ask_speaks_while_it_writes_and_pushes_nothing(h, voice) -> None:
    h.register()
    h.turns.outcome = TurnOutcome(status="replied", text="Two o'clock. Time for lunch.",
                                  raw="Two o'clock. Time for lunch.")
    h.turns.deltas = ["Two o'", "clock. Time ", "for lunch."]
    h.turns.delta_gap = 0.3
    frames = _ask(h)
    texts = [f for f in frames if isinstance(f, dict)]
    final = next(f for f in texts if f["type"] == "final")
    replies = [f for f in texts if f["type"] == "reply_text"]
    assert [f["text"] for f in replies] == h.turns.deltas
    # The first sentence's audio arrives before the last delta.
    audio = [f for f in frames if isinstance(f, int)]
    assert set(audio) == {640} and len(audio) == 10  # 0.1 s per sentence
    assert frames.index(final) < frames.index(640) < frames.index(replies[-1])
    assert voice.spoken == ["Two o'clock. ", "Time for lunch. "]
    # The phone's audio reached STT as a call's 48 kHz stereo.
    assert voice.stt_query == {"sample_rate": "48000", "channels": "2"}
    assert voice.stt_bytes == 10 * 3840
    call = h.turns.calls[0]
    assert (call["conv"], call["kind"], call["content"]) == (
        final["conversation_id"], "quick", "what time is it" + SPOKEN_SUFFIX)
    # The user heard it with the sheet open: no push.
    time.sleep(0.2)
    assert h.push.sent == [] and not h.app._asking


def test_ask_silence_reply_is_not_spoken(h, voice) -> None:
    h.turns.outcome = TurnOutcome(status="replied", text="[SILENCE]", raw="[SILENCE]")
    h.turns.deltas = ["[SIL", "ENCE]"]
    frames = _ask(h)
    assert _types(frames) == ["partial", "final", "done"]
    assert frames[-1] == {"type": "done", "status": "silent", "message": None}
    assert voice.tts_opened == 0


def test_ask_reply_text_drops_markers_and_done_carries_the_final_reply(h, voice) -> None:
    """Markers never reach the sheet, split or not; ``done`` brings the reply after any ``[REPLY]`` scratch."""
    h.turns.outcome = TurnOutcome(status="replied", text="It is noon.", raw="It is noon.")
    h.turns.deltas = ["Let me check. [REP", "LY] It is noon. [SIL", "ENCE] [FILE:/tmp/c", "lock.png] [NO_POST", "]"]
    frames = _ask(h)
    shown = "".join(f["text"] for f in frames if isinstance(f, dict) and f["type"] == "reply_text")
    assert "[" not in shown and "]" not in shown and "FILE" not in shown
    assert "Let me check." in shown and "It is noon." in shown
    assert frames[-1]["status"] == "replied" and frames[-1]["message"]["text"] == "It is noon."
    assert voice.spoken == ["Let me check. ", "It is noon. "]


def test_ask_bare_bracket_at_the_end_is_flushed(h, voice) -> None:
    h.turns.outcome = TurnOutcome(status="replied", text="Pick [", raw="Pick [")
    h.turns.deltas = ["Pick ", "["]
    frames = _ask(h)
    assert [f["text"] for f in frames if isinstance(f, dict) and f["type"] == "reply_text"] == ["Pick ", "["]


def test_ask_without_a_voice_server_ends_with_an_error(h, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_VOICE_SERVER_URL", raising=False)
    try:
        with _asking(h) as ws:
            frames = _ask_frames(ws)
    except Exception:  # noqa: BLE001 (refused at the upgrade is as good)
        frames = [{"type": "ended", "reason": "error"}]
    assert frames == [{"type": "ended", "reason": "error"}]
    assert h.turns.calls == []


def test_ask_failed_turn_ends_with_its_notice(h, voice) -> None:
    h.turns.outcome = TurnOutcome(status="failed", text="Agent stalled: boom")
    frames = _ask(h)
    cid = next(f for f in frames if isinstance(f, dict) and f["type"] == "final")["conversation_id"]
    notice = h.shown(cid)[-1]
    assert (notice.role, notice.shown) == ("notice", "Agent stalled: boom")
    assert frames[-1]["type"] == "done" and frames[-1]["status"] == "failed"
    assert frames[-1]["message"]["text"] == "Agent stalled: boom"


@pytest.mark.timeout(30)  # were the fix lost, the socket would never close
def test_ask_turn_crash_ends_with_failed_done(h, voice, monkeypatch) -> None:
    """An internal error in the turn task still ends the socket with ``done`` (failed), never a bare close."""
    async def broken(*args, **kwargs):
        raise RuntimeError("store is gone")

    monkeypatch.setattr(h.app, "_store_reply", broken)
    frames = _ask(h)
    assert _types(frames) == ["partial", "final", "done"]
    assert frames[-1] == {"type": "done", "status": "failed", "message": None}
    eventually(lambda: not h.app._asking)


def test_ask_hung_tts_still_ends_with_done(h, voice, monkeypatch) -> None:
    from claude_assistant import speech

    monkeypatch.setattr(speech, "TTS_IDLE_TIMEOUT_S", 0.3)
    voice.tts_hang = True
    started = time.monotonic()
    frames = _ask(h)
    assert time.monotonic() - started < 3
    assert frames[-1]["type"] == "done" and frames[-1]["status"] == "replied"
    assert 640 not in frames
    eventually(lambda: voice.tts_closed == voice.tts_opened == 1)


async def _served(h, use):
    """Serve the app on a real uvicorn server (on the app's loop) and run ``await use(base_url)``."""
    import socket

    import uvicorn

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(h.app.app, log_level="warning"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        return await use(f"http://127.0.0.1:{listener.getsockname()[1]}")
    finally:
        server.should_exit = True
        await serving


def test_ask_closed_during_recognition_asks_nothing(h, voice) -> None:
    """The user taps stop, then closes the sheet before the transcript is back: no conversation, no turn."""
    voice.stt_delay = 0.5

    async def ask_then_close(base: str) -> None:
        # Through a real server, which (unlike the test client) does not cancel the handler on close.
        url = base.replace("http", "ws") + f"/app/v2/ask?topic={h.topic()}"
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url, headers=h.headers) as ws:
                for frame in _phone_speech():
                    await ws.send_bytes(frame)
                await ws.send_str(json.dumps({"type": "end"}))
                assert json.loads((await ws.receive()).data) == {"type": "partial", "text": "what"}
        await asyncio.sleep(1.0)  # the transcript arrives after the socket closed

    h.run(_served, h, ask_then_close)
    assert voice.stt_bytes and h.turns.calls == [] and _quick_conversations(h) == []


def test_ask_unstreamed_reply_is_still_sent_and_spoken(h, voice) -> None:
    """A backend that does not stream gives the whole reply at the end, as voice handles it."""
    frames = _ask(h)
    texts = [f for f in frames if isinstance(f, dict)]
    assert texts[2] == {"type": "reply_text", "text": "hello"}
    assert texts[-1]["status"] == "replied" and texts[-1]["message"]["text"] == "hello"
    assert voice.spoken == ["hello "] and 640 in frames


def test_ask_no_speech_ends(h, voice, monkeypatch) -> None:
    from claude_assistant import speech

    monkeypatch.setattr(speech, "END_OF_SPEECH_PAUSE_SECONDS", 0.3)
    no_speech = [{"type": "ended", "reason": "no_speech"}]
    # Quiet audio until the pause runs out.
    with _asking(h) as ws:
        for _ in range(5):
            ws.send_bytes(bytes(640))
        assert _ask_frames(ws) == no_speech
    # Sound the recognizer found no words in.
    voice.transcript = "..."
    assert _ask(h) == [{"type": "partial", "text": "what"}, *no_speech]
    assert h.turns.calls == [] and _quick_conversations(h) == []


def test_ask_recognition_failure_ends_with_error(h, voice) -> None:
    voice.stt_error = True
    assert _ask(h) == [{"type": "partial", "text": "what"}, {"type": "ended", "reason": "error"}]
    assert h.turns.calls == [] and _quick_conversations(h) == []


def test_ask_with_a_full_pool_sends_queued(h, voice, monkeypatch) -> None:
    monkeypatch.setattr(h.core.runtime, "would_wait", lambda conv: True)
    h.turns.waiting.set()
    with _asking(h) as ws:
        _say(ws)
        assert ws.receive_json() == {"type": "partial", "text": "what"}
        assert ws.receive_json()["type"] == "final"
        # After final, as the protocol orders it; the question waits its turn.
        assert ws.receive_json() == {"type": "queued"}
        h.turns.waiting.clear()
        rest = _ask_frames(ws)
    assert rest[0] == {"type": "reply_text", "text": "hello"} and rest[-1]["type"] == "done"


def test_ask_socket_closed_early_turn_continues(h, voice) -> None:
    """Closing mid-reply abandons only the spoken audio: the turn finishes, stores and pushes its reply."""
    h.register()
    h.turns.outcome = TurnOutcome(status="replied", text="Two o'clock. Time for lunch.",
                                  raw="Two o'clock. Time for lunch.")
    h.turns.deltas = ["Two o'clock. ", "Time for lunch."]
    h.turns.delta_gap = 0.5
    with _asking(h) as ws:
        _say(ws)
        while ws.receive().get("bytes") is None:
            pass  # until the first spoken frame
    [(conversation, *_)] = _quick_conversations(h)
    eventually(lambda: h.messages(conversation.id) == [
        ("user", "what time is it"), ("agent", "Two o'clock. Time for lunch."),
    ])
    eventually(lambda: h.bodies() == ["Two o'clock. Time for lunch."])
    # The speech was abandoned: its TTS stream closed, and the second sentence never went to it.
    eventually(lambda: voice.tts_closed == voice.tts_opened == 1)
    assert voice.spoken == ["Two o'clock. "]


def test_ask_socket_closed_while_listening_starts_nothing(h, voice) -> None:
    with _asking(h) as ws:
        for frame in _phone_speech(5):
            ws.send_bytes(frame)
    time.sleep(0.3)
    assert h.turns.calls == [] and _quick_conversations(h) == []


def test_ask_turn_stores_what_was_shown_and_said_in_one_row(tmp_path, monkeypatch) -> None:
    """On the real turn path (a scripted process), the question's row keeps the transcript and the prompt."""
    h = V2Harness(tmp_path, monkeypatch)
    server = FakeVoiceServer()
    try:
        h.run(server.start)
        monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", server.url)
        frames = _ask(h)
        cid = next(f for f in frames if isinstance(f, dict) and f["type"] == "final")["conversation_id"]
        rows = h.store.messages.said_in(cid)
        assert [(m.role, m.shown, m.said) for m in rows][0] == (
            "user", "what time is it", "what time is it" + SPOKEN_SUFFIX)
        assert [m.role for m in rows] == ["user", "agent"]
    finally:
        h.run(server.stop)
        h.close()


# --- A retired agent's topic ---


def test_a_conversation_of_a_closed_top_level_topic_stays_readable_but_takes_no_messages(h, tmp_path) -> None:
    make_topics(h.store, tmp_path, ("retired",))
    topic = h.store.topics.id_of("retired")
    cid = h.store.conversations.create(topic, "chat", link=("app", None), title="Plans").id
    h.app._store(cid, "user", "What's the plan?")
    h.app._store(cid, "agent", "Ship it.")
    h.store.db.execute("UPDATE topics SET state='closed' WHERE id=?", (topic,))
    shown = [(m["role"], m["text"]) for m in h.get(f"/conversations/{cid}/messages").json()["messages"]]
    assert shown == [("user", "What's the plan?"), ("agent", "Ship it.")]
    r = h.follow_up(cid, "And then?")
    assert r.status_code == 503 and r.json()["error"] == "unavailable"  # its agent is not configured
    assert h.messages(cid) == [("user", "What's the plan?"), ("agent", "Ship it.")]
    assert h.turns.calls == []


# --- Startup ---


def _main_with_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: str = "") -> None:
    """Run main.main() against a one-agent instance with the app enabled (plus *extra* agents.yaml lines)."""
    from claude_assistant import main
    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "agents.yaml").write_text("app_enabled: true\n" + extra)
    monkeypatch.setattr("claude_assistant.instance._resolve_paths", lambda: (tmp_path, config_dir))
    main.main()


def _record_core(monkeypatch) -> dict:
    from claude_assistant import main
    ran: dict = {}

    async def core_run(self) -> None:
        ran["core"] = self

    monkeypatch.setattr("claude_assistant.instance.ClaubCore.run", core_run)
    return ran


def test_main_wires_the_app_connector(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CLAUB_APP_PORT", "9555")
    monkeypatch.delenv("CLAUB_FCM_CREDENTIALS", raising=False)
    ran = _record_core(monkeypatch)
    _main_with_app(monkeypatch, tmp_path)
    core = ran["core"]
    assert type(core.home).__name__ == "DiscordConnector"
    [app] = [c for c in core._connectors if c is not core.home]
    assert isinstance(app, AppConnector) and app.port == 9555 and app.core is core
    assert isinstance(app.push, NoPush)
    # The instance's Web Push key is made at the first start, private to it.
    key = tmp_path / "data" / "webpush" / "vapid-private.pem"
    assert key.stat().st_mode & 0o777 == 0o600 and len(app.webpush.public_key) == 87
    assert core.reach_engine.store is app.reach and app.store is core.runtime.store
    assert core.runtime.store.path == tmp_path / "data" / "claub.sqlite3"


def test_an_unreadable_web_push_key_turns_web_push_off_and_the_bot_starts(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("CLAUB_FCM_CREDENTIALS", raising=False)
    (tmp_path / "data" / "webpush").mkdir(parents=True)
    (tmp_path / "data" / "webpush" / "vapid-private.pem").write_text("not a key")
    ran = _record_core(monkeypatch)
    _main_with_app(monkeypatch, tmp_path)
    core = ran["core"]
    [app] = [c for c in core._connectors if c is not core.home]
    assert app.webpush is None and "webpush" not in app.v2.capabilities()
    assert core.health.snapshot()["webpush"]["ok"] is False


def test_bad_fcm_credentials_fail_startup(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CLAUB_FCM_CREDENTIALS", str(tmp_path / "missing.json"))
    with pytest.raises(FileNotFoundError):
        _main_with_app(monkeypatch, tmp_path)


def test_app_connector_has_no_discord_dependency() -> None:
    source = Path(app_module.__file__).read_text()
    assert "import discord" not in source and "voice_recv" not in source
