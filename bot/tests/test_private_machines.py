"""Private machines (``claub.yaml`` ``machines.<name>.private``): their conversations run only on the machine's own
local models, and nothing of them reaches a cloud model, a push service or another topic's agent; they see
everything else.

Design: docs/superpowers/specs/2026-12-20-private-machines-design.md.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from claude_assistant.agent_process import ConfigurationError
from claude_assistant.agy_policy import build_policy, evaluate_tool_call
from claude_assistant.archive import ArchiveRegistry
from claude_assistant.claub_config import compile_config
from claude_assistant.machines import ensure_machines, is_private, private_refusal
from claude_assistant.local_process import LocalClaudeProcess
from claude_assistant.model_catalog import with_local_models
from claude_assistant.opencode_process import OpenCodeProcess
from claude_assistant.providers import CLAUDE, PROVIDERS, ModelOption
from claude_assistant.store import Store
from tests.fakes import V2Harness, make_topics
from tests.test_moved_prompt import moved  # noqa: F401 (fixture)
from tests.test_notifications_service import devices, fcm, say, web

LOCAL = {"host": "local", "title": "Local", "private": True}
MACHINES = {"local": LOCAL, "playground": {"host": "playground", "title": "Playground"}}
LOCAL_MODELS = {"url": "http://llm:8080", "key": "${LLM_KEY}", "wake": None, "status": True,
                "models": {"qwen4": {"label": "Qwen4 (local)", "context": 110592, "output": 8192, "vision": True}}}


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# --- Config ---

def test_claub_yaml_takes_a_private_machine_and_local_models(tmp_path: Path) -> None:
    source = tmp_path / "config"
    _w(source / "claub.yaml", yaml.safe_dump({"version": 1, "machines": {"local": LOCAL}, "local_models": {
        "url": "http://llm:8080/", "key": "${LLM_KEY}",
        "models": {"qwen4": {"label": "Qwen4 (local)", "context": 110592, "vision": True}}}}))
    compile_config(source, tmp_path / "out")
    agents = yaml.safe_load((tmp_path / "out" / "agents.yaml").read_text())
    assert agents["machines"]["local"] == LOCAL
    assert agents["local_models"] == LOCAL_MODELS


@pytest.mark.parametrize(("spec", "error"), [
    ({"host": "local", "private": "yes"}, "machines.local.private"),
    ({"host": "local", "models": {"local/x": "X"}}, "machines.local.models: unknown field"),
    ({"host": "local", "secret": True}, "machines.local.secret: unknown field"),
])
def test_claub_yaml_refuses_a_bad_private_machine(tmp_path: Path, spec: dict, error: str) -> None:
    source = tmp_path / "config"
    _w(source / "claub.yaml", yaml.safe_dump({"version": 1, "machines": {"local": spec}}))
    with pytest.raises(ValueError, match=error):
        compile_config(source, tmp_path / "out")


def test_only_a_private_machine_is_private() -> None:
    assert is_private(MACHINES, "local")
    assert not is_private(MACHINES, "playground") and not is_private(MACHINES, None)
    assert not is_private(MACHINES, "gone")


# --- Models: only the machine's own ---

def test_a_private_machine_runs_only_local_models() -> None:
    assert private_refusal(MACHINES, "local", "local", "local/qwen4") is None
    for backend, model in (("claude", None), ("claude", "opus"), ("codex", "gpt-6-luna"), ("agy", "gemini-4")):
        assert "private machine 'local'" in private_refusal(MACHINES, "local", backend, model)
    assert private_refusal(MACHINES, "playground", "claude", "opus") is None
    assert private_refusal(MACHINES, None, "claude", "opus") is None


def _private_runtime(moved):  # noqa: F811
    runtime, topics, _ = moved()
    runtime.config.machines.update(MACHINES)
    object.__setattr__(runtime.config, "local_models", LOCAL_MODELS)
    ensure_machines(runtime.store, runtime.layout, runtime.config.machines)
    local = runtime.store.topics.machine_topic("local")
    child = runtime.store.topics.create_child(local.id, "Health", actor="test")
    (runtime.layout.home / "remote").mkdir(exist_ok=True)
    (runtime.layout.home / "remote" / "ssh_config").write_text("Host local\n")
    return runtime, local, child


def test_a_private_topic_refuses_a_cloud_model_and_runs_opencode_through_the_proxy(moved) -> None:  # noqa: F811
    runtime, local, child = _private_runtime(moved)
    conv = runtime.store.conversations.create(child.id, "chat").id
    with pytest.raises(ConfigurationError, match="private machine 'local'"):
        runtime.builder.build_process("local", conv)  # the instance's default model is Claude's
    runtime.store.topics.set_setting(local.id, "model", "local/qwen4", actor="test")
    process = runtime.builder.build_process("local", conv)
    assert isinstance(process, OpenCodeProcess) and process.remote is not None
    assert process.local.base_url == f"http://127.0.0.1:{process.remote.port}/llm/{conv}"
    assert process.local.token == runtime.builder.harness_auth.token("local", conv)
    assert process.hidden_roots == []  # a private machine's processes see everything
    process.discard_private_files()


def test_an_agents_topic_runs_a_local_model_on_claude_code_through_the_proxy(moved, monkeypatch) -> None:  # noqa: F811
    runtime, _, _ = _private_runtime(moved)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "cloud-secret")
    conv = runtime.new_conversation("research", "chat")
    runtime.store.conversations.set_model_override(conv, "local/qwen4")
    process = runtime.builder.build_process("research", conv)
    assert isinstance(process, LocalClaudeProcess)
    cmd = process._build_command(None)
    assert cmd[cmd.index("--model") + 1] == "qwen4"
    env = process._env()
    process.discard_private_files()
    assert env["ANTHROPIC_BASE_URL"] == f"http://127.0.0.1:9400/llm/{conv}"
    assert env["ANTHROPIC_AUTH_TOKEN"] == runtime.builder.harness_auth.token("research", conv)
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == env["CLAUDE_CODE_SUBAGENT_MODEL"] == "qwen4"
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "110592"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env  # no Anthropic credential reaches the local server
    # Its generated config's rules hold as for any agent.
    assert "--settings" in cmd


def test_an_unknown_local_model_fails_naming_the_instances(moved) -> None:  # noqa: F811
    runtime, _, _ = _private_runtime(moved)
    conv = runtime.new_conversation("research", "chat")
    runtime.store.conversations.set_model_override(conv, "local/nope")
    with pytest.raises(ConfigurationError, match="no local model 'nope'.*local/qwen4"):
        runtime.builder.build_process("research", conv)


def test_other_topics_processes_are_kept_out_of_private_folders(moved) -> None:  # noqa: F811
    runtime, _, _ = _private_runtime(moved)
    hidden = runtime.layout.machine_dir("local")
    process = runtime.builder.build_process("research", runtime.new_conversation("research", "chat"))
    assert process.hidden_roots == [hidden]
    cmd = process._build_command(None)
    permissions = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]
    text = Path(cmd[cmd.index("--append-system-prompt-file") + 1]).read_text()
    process.discard_private_files()
    root = hidden.resolve().as_posix()
    assert {f"Read(/{root}/**)", f"Glob(/{root}/**)", f"Grep(/{root}/**)"} <= set(permissions["deny"])
    assert f"Private machines' folders ({hidden})" in text and "never read, search or list them" in text
    # Playground (not private) is still readable, and its processes are kept out of the private one too.
    assert runtime.builder.hidden_roots("playground") == [hidden]


def test_agy_policy_never_reads_a_hidden_root(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    hidden = tmp_path / "machines" / "local"
    (hidden / "topics").mkdir(parents=True)
    (tmp_path / "machines" / "playground").mkdir()
    policy = build_policy(workspace=ws, config_dir=None, hidden_roots=[hidden])
    policy["allow_read"] = True
    assert evaluate_tool_call(policy, "view_file", {"AbsolutePath": str(tmp_path / "machines" / "playground" / "x")})[0]
    allowed, reason = evaluate_tool_call(policy, "view_file", {"AbsolutePath": str(hidden / "topics" / "x")})
    assert not allowed and "private machine" in reason


def test_the_picker_lists_the_local_models_when_the_instance_uses_them() -> None:
    listed = [ModelOption("opus", "Opus")]
    got = with_local_models(listed, LOCAL_MODELS, PROVIDERS)
    assert [(o.value, o.label, o.backend) for o in got][1:] == [("local/qwen4", "Qwen4 (local)", "local")]
    assert [o.value for o in with_local_models(listed, LOCAL_MODELS, (CLAUDE,))] == ["opus"]
    assert with_local_models(listed, None, PROVIDERS) == listed


# --- Memory: one way ---

def test_memory_hides_a_private_machine_from_every_other_topic(store: Store, tmp_path: Path) -> None:
    layout = make_topics(store, tmp_path, ("main",))
    ensure_machines(store, layout, MACHINES)
    local = store.topics.machine_topic("local")
    health = store.topics.create_child(local.id, "Health", actor="test")
    mine = store.conversations.create(health.id, "chat").id
    store.messages.record(mine, "user", "chat", said="my blood pressure is fine")
    theirs = store.conversations.create(store.topics.id_of("main"), "chat").id
    store.messages.record(theirs, "user", "chat", said="the blood donation drive")
    registry = ArchiveRegistry(store, lambda: [n for n in MACHINES if is_private(MACHINES, n)])

    outside = registry.for_conversation("main", theirs)
    hits = outside.search("blood").hits
    assert [h.conversation.id for h in hits] == [theirs]
    assert outside.messages(mine) == [] and mine not in {c.id for c in outside.recent(50)}

    inside = registry.for_conversation("local", mine)
    assert {h.conversation.id for h in inside.search("blood").hits} == {mine, theirs}


def test_private_machines_are_isolated_from_each_other_and_isolated_sees_only_itself(store: Store, tmp_path: Path) -> None:
    from claude_assistant.machines import is_isolated

    machines = {
        "local": {"host": "local", "title": "Local", "private": True},
        "local-ab": {"host": "local-ab", "title": "Local AB", "private": True, "isolated": True},
    }
    layout = make_topics(store, tmp_path, ("main",))
    ensure_machines(store, layout, machines)
    local = store.topics.machine_topic("local")
    ab = store.topics.machine_topic("local-ab")
    c_main = store.conversations.create(store.topics.id_of("main"), "chat").id
    c_local = store.conversations.create(local.id, "chat").id
    c_ab = store.conversations.create(ab.id, "chat").id
    for cid in (c_main, c_local, c_ab):
        store.messages.record(cid, "user", "chat", said="sharedkeywordzebra")

    registry = ArchiveRegistry(
        store,
        lambda: [n for n in machines if is_private(machines, n)],
        lambda: [n for n in machines if is_isolated(machines, n)],
    )
    assert {h.conversation.id for h in registry.for_conversation("main", c_main).search("sharedkeywordzebra").hits} == {c_main}
    assert {h.conversation.id for h in registry.for_conversation("local", c_local).search("sharedkeywordzebra").hits} == {c_local, c_main}
    assert {h.conversation.id for h in registry.for_conversation("local-ab", c_ab).search("sharedkeywordzebra").hits} == {c_ab}


def test_hidden_roots_hides_other_private_machines(moved) -> None:  # noqa: F811
    runtime, _, _ = _private_runtime(moved)
    runtime.config.machines["local-ab"] = {"host": "local-ab", "title": "Local AB", "private": True, "isolated": True}
    assert runtime.builder.hidden_roots("local") == [runtime.layout.machine_dir("local-ab")]
    assert runtime.builder.hidden_roots("local-ab") == [runtime.layout.machine_dir("local")]
    assert set(runtime.builder.hidden_roots("playground")) == {
        runtime.layout.machine_dir("local"), runtime.layout.machine_dir("local-ab"),
    }


# --- Titles and pushes ---

@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, webpush=True, config={"machines": dict(MACHINES)})
    ensure_machines(harness.store, harness.app.core.runtime.layout, MACHINES)
    yield harness
    harness.close()


def _private_conversation(h) -> str:
    local = h.store.topics.machine_topic("local")
    child = h.store.topics.create_child(local.id, "Health", actor="test")
    cid = h.app._new_conversation("local", "chat", "my blood test results", topic_id=child.id,
                                  title="my blood test results")
    h.store.db.execute("UPDATE conversations SET title_provisional=1 WHERE id=?", (cid,))  # a new one's first words
    return cid


def test_a_private_push_says_only_that_there_is_a_message(h) -> None:
    devices(h)
    cid = _private_conversation(h)
    say(h, cid, "Your LDL is 92.", agent="local")
    (phone,), (tab,) = fcm(h, "tok-phone"), web(h)
    for push in (phone, tab):
        assert push["body"] == "New message" and push["title"] == ""
        assert push["topic_path"] == "Local" and push["topic_title"] == "Local"
        assert "LDL" not in json.dumps(push) and "blood" not in json.dumps(push) and "Health" not in json.dumps(push)


def test_a_private_conversation_is_titled_by_its_backend_never_by_the_one_shot(h, monkeypatch) -> None:
    calls: list[str] = []

    async def one_shot(source, model, providers):
        calls.append(source)
        return "Cloud title"

    monkeypatch.setattr("claude_assistant.app_connector.generate_title", one_shot)
    cid = _private_conversation(h)
    h.run(h.app._retitle, "local", cid, "my blood test results")
    assert calls == [] and h.store.conversations.get(cid).title_provisional

    slot = type("Slot", (), {"conv": cid, "agent": "local"})()
    h.app.core.runtime._backend_titled(slot, "Blood test review")
    conversation = h.store.conversations.get(cid)
    assert conversation.title == "Blood test review" and not conversation.title_provisional
    h.app.core.runtime._backend_titled(slot, "Something else")  # only a provisional title is replaced
    assert h.store.conversations.get(cid).title == "Blood test review"


def test_a_private_machines_topics_say_so_on_the_wire(h) -> None:
    local = h.store.topics.machine_topic("local")
    child = h.store.topics.create_child(local.id, "Health", actor="test")
    for topic_id in (local.id, child.id):
        body = h.client.get(f"/app/v2/topics/{topic_id}", headers=h.headers).json()
        assert body["private"] is True and body["machine"] == "local"
    play = h.store.topics.machine_topic("playground").id
    assert "private" not in h.client.get(f"/app/v2/topics/{play}", headers=h.headers).json()
    assert "private" not in h.client.get(f"/app/v2/topics/{h.topic()}", headers=h.headers).json()
