"""An instance without Discord (no ``DISCORD_BOT_TOKEN``): the app is its one connector.

It starts with no Discord connection attempted; alerts and failure notices
reach the app; reminders go to the app (and escalate to a call on the
phone) whether or not a phone is ready; and an agent's
``join_voice_channel`` rings the phone in the conversation it calls from.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_assistant import instance as instance_module
from claude_assistant import main as main_module
from claude_assistant.app_connector import AppConnector, NOTICE_CONVERSATION_TITLE
from claude_assistant.reach import Step
from tests.test_app_voice import FakeSession, Harness, eventually


@pytest.fixture(autouse=True)
def _voice_server(monkeypatch):
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch, discord=False)
    yield harness
    harness.close()


def _main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agents_yaml: str) -> dict:
    """``main.main()`` with no ``DISCORD_BOT_TOKEN``; the core's ``run`` only records the core."""
    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("CLAUB_FCM_CREDENTIALS", raising=False)
    monkeypatch.setattr(main_module, "load_dotenv", lambda *args, **kwargs: None)
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "agents.yaml").write_text(agents_yaml)
    monkeypatch.setattr("claude_assistant.instance._resolve_paths", lambda: (tmp_path, config_dir))

    def no_discord(*args, **kwargs):
        raise AssertionError("an instance without DISCORD_BOT_TOKEN made a Discord connector")

    monkeypatch.setattr(instance_module.DiscordConnector, "__init__", no_discord)
    ran: dict = {}

    async def core_run(self) -> None:
        ran["core"] = self

    monkeypatch.setattr(instance_module.ClaubCore, "run", core_run)
    main_module.main()
    return ran


def test_it_starts_on_the_app_alone(monkeypatch, tmp_path, caplog) -> None:
    yaml = "app_enabled: true\nvoice_channel_id: '123'\n"
    core = _main(monkeypatch, tmp_path, yaml)["core"]
    assert [c.name for c in core._connectors] == ["app"]
    assert isinstance(core.home, AppConnector) and core.outreach is core.home
    assert "voice_channel_id and allowed_user_ids are unused" in caplog.text


def test_the_stale_snapshot_sweep_runs_before_this_runs_snapshot(monkeypatch, tmp_path) -> None:
    """The sweep removes every claub-config-* dir, so after _resolve_paths it would delete the live config."""
    calls: list[str] = []
    real_load = instance_module.load_config

    def load(path):
        calls.append("config read from the snapshot")
        return real_load(path)

    monkeypatch.setattr(main_module, "remove_stale_snapshots", lambda *a: calls.append("sweep"))
    monkeypatch.setattr(instance_module, "load_config", load)
    _main(monkeypatch, tmp_path, "app_enabled: true\n")
    assert calls == ["sweep", "config read from the snapshot"]


def test_the_app_binds_where_configured(monkeypatch, tmp_path) -> None:
    assert _main(monkeypatch, tmp_path, "app_enabled: true\n")["core"].home.host == "0.0.0.0"
    core = _main(monkeypatch, tmp_path, "app_enabled: true\napp_bind: 127.0.0.1\napp_auth: local\n")["core"]
    assert core.home.host == "127.0.0.1" and core.home.v2.auth.mode == "local"


def test_push_off_sends_nothing_and_makes_no_webpush_key(monkeypatch, tmp_path) -> None:
    """``app.push: false``: no FCM sender (a credentials file is not even read) and no Web Push key."""
    from claude_assistant import push as push_module
    from claude_assistant.push import NoPush
    monkeypatch.setattr(push_module, "build_sender", lambda http: pytest.fail("FCM was built with push off"))
    core = _main(monkeypatch, tmp_path, "app_enabled: true\napp_push: false\n")["core"]
    assert isinstance(core.home.push, NoPush) and core.home.webpush is None
    assert not (tmp_path / "data" / "webpush").exists()


def test_without_discord_or_the_app_it_does_not_start(monkeypatch, tmp_path, caplog) -> None:
    with pytest.raises(SystemExit) as refused:
        _main(monkeypatch, tmp_path, "app_enabled: false\n")
    assert refused.value.code == 1
    assert "no connector" in caplog.text


def _latest(h: Harness):
    """The latest app conversation, or None."""
    latest = h.store.conversations.linked_to("app", limit=1, include_closed=False)
    return latest[0][0] if latest else None


def _notices(h: Harness) -> list:
    latest = _latest(h)
    return [m for m in h.store.messages.list_for_client(latest.id) if m.role == "notice"] if latest else []


def test_an_alert_reaches_the_app_and_is_pushed(h) -> None:
    # This checks delivery outside quiet hours, even when the suite runs overnight.
    with patch("claude_assistant.app_connector.datetime") as clock:
        clock.now.return_value = datetime(2026, 11, 28, 12)
        h.run(h.core.alert, "Claub test: scheduler is failing: boom")
    # The agent had no app conversation: on an instance without Discord one is opened for it.
    latest = _latest(h)
    assert latest is not None and latest.title == NOTICE_CONVERSATION_TITLE
    assert [m.shown for m in _notices(h)] == ["Claub test: scheduler is failing: boom"]
    eventually(lambda: h.pushed("message"))


def test_the_app_is_home_and_has_nothing_to_connect_to_before_a_notice(h) -> None:
    assert h.core.home is h.app
    assert h.run(h.app.wait_until_connected) is None


def test_a_failure_notice_reaches_the_app_and_is_pushed(h) -> None:
    h.run(h.core.notify, "main", "Scheduled task failed: boom")
    assert [m.shown for m in _notices(h)] == ["Scheduled task failed: boom"]
    eventually(lambda: h.pushed("message"))
    # A second one goes into the same conversation.
    h.run(h.core.notify, "main", "Scheduled task failed again")
    assert [m.shown for m in _notices(h)] == ["Scheduled task failed: boom", "Scheduled task failed again"]


def test_a_notice_that_is_not_a_failure_is_a_note(h) -> None:
    h.run(h.core.notify, "main", "Schedule created: `0 9 * * *` — morning", failure=False)
    assert [(m.shown, m.notice) for m in _notices(h)] == [("Schedule created: `0 9 * * *` — morning", "note")]


def test_a_reminder_escalates_to_a_call_on_the_phone(h) -> None:
    assert h.app.outreach_ready()
    r = h.run(h.core.reach_engine.reach_user, "main", "Flight in an hour", step=Step.CALL, reminder=True, top_step=None)
    assert r is not None and h.core.owner(r.conversation_id) is h.app
    eventually(lambda: h.pushed("call"))
    assert FakeSession.made and FakeSession.made[0].prompt.startswith("[You are calling the user about this reminder")


def test_a_reminder_goes_to_the_app_with_no_phone_ready(h) -> None:
    """No device that can ring: the reminder is still the app's (shown there, pushed to browsers), not dropped."""
    h.store.devices.remove("dev-1")
    assert not h.app.outreach_ready()
    r = h.run(h.core.reach_engine.reach_user, "main", "Bins out", step=Step.NAG, reminder=True, top_step=None)
    assert r is not None and h.core.owner(r.conversation_id) is h.app
    carrier = h.store.messages.carrying(r.id)
    assert carrier is not None and h.store.messages.get(carrier).conversation_id == r.conversation_id


def test_join_voice_channel_rings_the_phone_in_the_calling_conversation(h) -> None:
    conversation = h.run(
        h.app.post_new_conversation, "main", h.core.runtime.new_conversation("main", "chat"), "Hello",
        kind="chat", title_source="Hello",
    )
    outcome: list[str] = []

    async def call() -> None:
        outcome.append(await h.core.voice.start_voice("main", "Ask about the trip", conversation))

    h.client.portal.start_task_soon(call)
    eventually(lambda: h.pushed("call"))
    data, _ = h.pushed("call")[0]
    assert data["conversation_id"] == conversation
    assert FakeSession.made[0].prompt == "Ask about the trip"
    assert h.core.voice.voice_busy


def test_the_voice_tool_is_offered_as_a_phone_call(h) -> None:
    from claude_assistant import embedded_mcp
    seen: dict = {}
    real = embedded_mcp.create_voice_server

    def record(known, join_voice=None, text_self=None, text_status=None, *, auth, phone=False):
        seen.update(join=join_voice, phone=phone)
        return real(known, join_voice, text_self, text_status, auth=auth, phone=phone)

    embedded_mcp.create_voice_server = record
    try:
        h.core._build_mcp_app()
    finally:
        embedded_mcp.create_voice_server = real
    assert seen["join"] is not None and seen["phone"] is True
