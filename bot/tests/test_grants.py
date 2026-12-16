"""Grants at process start: a process gets only its topic's connections, each secret only in its server."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_config import compile_config
from claude_assistant.config import discover_skills, load_config
from claude_assistant.grants import fill_references, granted, process_env, tool_server
from claude_assistant.store import Store
from tests.fakes import make_topics

SECRET = "s3cret-google-token"


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch) -> AgentRuntime:
    source = tmp_path / "config"
    source.mkdir()
    (source / "claub.yaml").write_text(yaml.safe_dump({
        "version": 1,
        "tools": {"mcp": {"allow": {"google": ["*"], "sandbox": ["*"], "memory": ["*"]}}},
        "mcp_servers": {
            "google": {"transport": "stdio", "command": "google-mcp",
                       "env": {"TOKEN": "${GOOGLE_TOKEN}", "WHO": "${CLAUB_AGENT_NAME}"}},
            "sandbox": {"transport": "stdio", "command": "uv", "args": ["run", "${MISSING:-server.py}"]},
            "steam": {"transport": "http", "url": "https://steam.example/mcp",
                      "headers": {"Authorization": "Bearer ${STEAM_KEY}"}},
        },
    }))
    generated = compile_config(source, tmp_path / "generated")
    monkeypatch.setenv("GOOGLE_TOKEN", SECRET)
    monkeypatch.setenv("STEAM_KEY", "steam-key")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    config_dir = generated.parent
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, ("main", "coach"), channels={"main": "1", "coach": "2"})
    store.topics.set_setting(store.topics.id_of("main"), "grants",
                             {"google": ["*"], "sandbox": ["*"], "reach": ["reach_user"]}, actor="test")
    store.topics.set_setting(store.topics.id_of("coach"), "grants",
                             {"google": ["*"], "sandbox": ["*"], "steam": ["*"]}, actor="test")
    rt = AgentRuntime(
        config=load_config(generated), layout=layout, store=store, config_dir=config_dir,
        mcp_config=config_dir / "mcp.json", all_skills=discover_skills(config_dir / "skills"),
    )
    yield rt
    store.close()


def _everything(process) -> str:
    """What the process is handed: its argv, its environment and every private file it was given."""
    argv = process._build_command(None)
    files = [Path(arg).read_text() for arg in argv if len(arg) < 1024 and Path(arg).is_file()]
    files += [path.read_text() for path in process._private_files.values()]
    return "\n".join([json.dumps(argv), json.dumps(process._env()), *files])


def _mcp_files(process) -> list[dict]:
    argv = process._build_command(None)
    at = argv.index("--mcp-config")
    out = []
    for arg in argv[at + 1:]:
        if not Path(arg).is_file():
            break
        out.append(json.loads(Path(arg).read_text()))
    return out


def test_a_topics_grants_pick_its_servers_and_tool_allows(runtime: AgentRuntime) -> None:
    process = runtime.builder.build_process("main", "c_x")
    servers = _mcp_files(process)[0]["mcpServers"]
    assert set(servers) == {"google", "sandbox"}
    assert {k: servers["google"]["env"][k] for k in ("TOKEN", "WHO")} == {"TOKEN": SECRET, "WHO": "main"}
    assert servers["sandbox"]["args"] == ["run", "server.py"]
    argv = process._build_command(None)
    assert {"mcp__reach__reach_user", "mcp__google__*", "mcp__sandbox__*"} <= set(argv[argv.index("--allowedTools") + 1:])
    coach = _mcp_files(runtime.builder.build_process("coach", "c_y"))[0]["mcpServers"]
    assert coach["steam"]["headers"] == {"Authorization": "Bearer steam-key"}


def test_a_secret_never_reaches_a_process_without_its_grant(runtime: AgentRuntime) -> None:
    """Review focus 3: neither the server nor its secret in argv, env or any file the process gets."""
    store = runtime.store
    coach = store.topics.id_of("coach")
    store.topics.revoke(coach, "google", actor="admin")
    child = store.topics.create_child(store.topics.id_of("main"), "No mail", actor="admin")
    store.topics.set_setting(child.id, "grants", {"sandbox": ["*"]}, actor="admin")
    in_child = store.conversations.create(child.id, "chat").id
    for agent, conv in (("coach", "c_coach"), ("main", in_child)):
        process = runtime.builder.build_process(agent, conv)
        seen = _everything(process)
        assert SECRET not in seen, agent
        assert "google-mcp" not in seen and "mcp__google__" not in seen, agent
        assert "discord-token" not in seen
        assert "GOOGLE_TOKEN" not in process._env()
    # The granted process has the secret in its 0600 MCP file only, not in its environment.
    granted_process = runtime.builder.build_process("main", "c_main")
    granted_process._build_command(None)
    assert SECRET not in json.dumps(granted_process._env())
    path = granted_process._private_files["granted"]
    assert SECRET in path.read_text() and path.stat().st_mode & 0o077 == 0


def test_the_environment_is_an_allowlist(monkeypatch) -> None:
    environ = {"PATH": "/bin", "HOME": "/root", "LC_ALL": "C", "CLAUDE_CODE_OAUTH_TOKEN": "t",
               "HASS_TOKEN": "x", "EXEC_BRIDGE_SECRET": "y", "MY_TOOL_URL": "u"}
    assert process_env(environ) == {"PATH": "/bin", "HOME": "/root", "LC_ALL": "C", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
    assert process_env(environ, ["MY_TOOL_URL"])["MY_TOOL_URL"] == "u"


def test_pass_env_star_keeps_the_whole_environment(runtime: AgentRuntime, monkeypatch) -> None:
    environ = {"PATH": "/bin", "AWS_PROFILE": "work", "ANTHROPIC_BEDROCK_BASE_URL": "https://b", "HASS_TOKEN": "x"}
    assert process_env(environ, ["*"]) == environ and process_env(environ, ["*"]) is not environ
    monkeypatch.setenv("AWS_PROFILE", "work")
    config = runtime.builder.config
    runtime.builder.config = config.__class__(**{**config.__dict__, "pass_env": ["*"]})
    env = runtime.builder.build_process("main", "c_1")._env()
    assert env["AWS_PROFILE"] == "work" and env["CLAUB_AGENT_NAME"] == "main"


def test_pass_env_reaches_the_process(runtime: AgentRuntime, monkeypatch) -> None:
    monkeypatch.setenv("HASS_URL", "http://hass")
    assert "HASS_URL" not in runtime.builder.build_process("main", "c_1")._env()
    config = runtime.builder.config
    runtime.builder.config = config.__class__(**{**config.__dict__, "pass_env": ["HASS_URL"]})
    assert runtime.builder.build_process("main", "c_1")._env()["HASS_URL"] == "http://hass"


def test_references_are_filled_with_defaults_and_left_empty_when_missing() -> None:
    env = {"A": "1"}
    assert fill_references({"x": ["${A}", "${B:-2}", "${C}", "$A"]}, env) == {"x": ["1", "2", "", "$A"]}


def test_shared_allow_rules_follow_the_grants(runtime: AgentRuntime) -> None:
    store = runtime.store
    store.topics.revoke(store.topics.id_of("main"), "google", actor="admin")
    process = runtime.builder.build_process("main", "c_1")
    argv = process._build_command(None)
    allow = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
    assert "mcp__google__*" not in allow and "mcp__sandbox__*" in allow and "mcp__memory__*" in allow


def test_an_undefined_grant_is_skipped() -> None:
    result = granted({"a": {"command": "a"}}, {"a": ["x"], "ghost": ["*"], "memory": ["search"]}, {})
    assert list(result.servers) == ["a"]
    assert result.allowed_tools == ["mcp__a__x", "mcp__memory__search"]
    everything = granted({"a": {"command": "a"}}, None, {})
    assert list(everything.servers) == ["a"] and everything.allowed_tools == ["mcp__a__*"] and everything.denied_tools == []
    assert "a" in everything.allowed_servers


def test_a_grant_of_some_tools_allows_those_and_denies_the_rest() -> None:
    """A listed grant is exactly those tools: their allows, the server's other known tools denied (which takes
    them out of the model's context), and the server out of the ones whose shared allows (``mcp__a__*``) apply.
    ``*`` is the whole server, allowed whole: a process has no prompt, so an unallowed tool could not be used."""
    definitions = {"a": {"command": "a"}, "b": {"command": "b"}}
    known = {"a": ["read", "write", "delete"], "b": ["x", "y"], "memory": ["search", "save"]}
    result = granted(definitions, {"a": ["read"], "b": ["*"], "memory": ["search"]}, {}, known=known)
    assert set(result.servers) == {"a", "b"}
    assert result.allowed_tools == ["mcp__b__*", "mcp__a__read", "mcp__memory__search"]
    assert result.denied_tools == ["mcp__a__write", "mcp__a__delete", "mcp__memory__save"]
    assert "b" in result.allowed_servers and "a" not in result.allowed_servers
    assert "memory" not in result.allowed_servers and "schedules" in result.allowed_servers
    whole = granted(definitions, {"a": ["*"], "b": ["*"]}, {}, known=known)
    assert whole.allowed_tools == ["mcp__a__*", "mcp__b__*"] and whole.denied_tools == [] and {"a", "b"} <= whole.allowed_servers


def test_a_process_granted_some_tools_gets_only_those(runtime: AgentRuntime) -> None:
    """End to end: the shared ``mcp__google__*`` allow is dropped for it, the listed tool allowed, the other
    known tools denied with ``--disallowedTools``; a server granted ``*`` keeps the shared allow."""
    store = runtime.store
    store.topics.learn_tools({"google": ["calendar_list", "gmail_search", "gmail_send"]})
    store.topics.set_setting(store.topics.id_of("main"), "grants",
                             {"google": ["calendar_list"], "sandbox": ["*"]}, actor="test")
    argv = runtime.builder.build_process("main", "c_1")._build_command(None)
    allow = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
    assert not any(rule.startswith("mcp__google__") for rule in allow) and "mcp__sandbox__*" in allow
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    assert "mcp__google__calendar_list" in allowed and not any(t.startswith("mcp__google__") and t != "mcp__google__calendar_list" for t in allowed)
    denied = argv[argv.index("--disallowedTools") + 1:]
    assert {"mcp__google__gmail_search", "mcp__google__gmail_send"} <= set(denied)
    assert "mcp__google__calendar_list" not in denied


def test_a_whole_grant_allows_the_whole_server(runtime: AgentRuntime) -> None:
    """``*`` allows every tool of the server, whatever the instance's own allows say; nothing is denied."""
    runtime.store.topics.learn_tools({"google": ["calendar_list", "gmail_send"]})
    argv = runtime.builder.build_process("coach", "c_1")._build_command(None)
    assert "mcp__google__*" in argv[argv.index("--allowedTools") + 1:] and "--disallowedTools" not in argv


def test_only_whole_servers_teach_their_tools(runtime: AgentRuntime) -> None:
    """A server granted in part lists only the tools its grant leaves in, so its init event never shrinks
    what is known of it; a server granted whole does teach."""
    store = runtime.store
    store.topics.learn_tools({"google": ["calendar_list", "gmail_send"]})
    store.topics.set_setting(store.topics.id_of("main"), "grants",
                             {"google": ["calendar_list"], "sandbox": ["*"]}, actor="test")
    process = runtime.builder.build_process("main", "c_1")
    event = {"type": "system", "subtype": "init", "session_id": "s_1",
             "mcp_servers": [{"name": "google", "status": "connected"}, {"name": "sandbox", "status": "connected"}],
             "tools": ["Read", "mcp__google__calendar_list", "mcp__sandbox__run"]}
    assert process._listed_tools(event) == ({"sandbox": ["run"]}, {"google": ["calendar_list"]})
    process.on_tools(*process._listed_tools(event)[:1], frozenset(), process._listed_tools(event)[1])
    assert store.topics.known_tools() == {"google": ["calendar_list", "gmail_send"], "sandbox": ["run"]}


def test_a_narrowed_server_still_learns_a_tool_added_later_so_it_is_denied(runtime: AgentRuntime) -> None:
    """A server granted in part lists the grant's tools and any it gained since (no deny names them yet): those
    are added to what is known, so the next process denies them too."""
    store = runtime.store
    store.topics.learn_tools({"google": ["calendar_list", "gmail_send"]})
    store.topics.set_setting(store.topics.id_of("main"), "grants",
                             {"google": ["calendar_list"], "sandbox": ["*"]}, actor="test")
    process = runtime.builder.build_process("main", "c_1")
    event = {"type": "system", "subtype": "init", "session_id": "s_1",
             "mcp_servers": [{"name": "google", "status": "connected"}],
             "tools": ["mcp__google__calendar_list", "mcp__google__drive_delete"]}
    whole, narrowed = process._listed_tools(event)
    process.on_tools(whole, process._reported(whole), narrowed)
    assert store.topics.known_tools()["google"] == ["calendar_list", "drive_delete", "gmail_send"]
    argv = runtime.builder.build_process("main", "c_2")._build_command(None)
    assert "mcp__google__drive_delete" in argv[argv.index("--disallowedTools") + 1:]


def test_every_stdio_server_gets_the_identity_and_the_three_paths_in_its_own_env(runtime: AgentRuntime) -> None:
    """Review M2: the identity does not depend on the CLI passing its environment to stdio servers; it names
    the workspace, the topic's folder and its top-level topic's."""
    store = runtime.store
    main = store.topics.id_of("main")
    child = store.topics.create_child(main, "Prep", actor="test")
    conv = runtime.new_conversation("main", "chat", topic_id=child.id)
    process = runtime.builder.build_process("main", conv)
    servers = _mcp_files(process)[0]["mcpServers"]
    ws = runtime.layout.workspace_dir
    identity = {"CLAUB_AGENT_NAME": "main", "CLAUB_CONVERSATION_ID": conv, "CLAUB_TOPIC_ID": child.id,
                "CLAUB_BROWSER_PROFILE": "main", "CLAUB_WORKSPACE": str(ws),
                "CLAUB_TOPIC_DIR": str(ws / "topics" / child.folder),
                "CLAUB_TOP_DIR": str(ws / "topics" / "main-000000")}
    assert servers["sandbox"]["env"] == identity
    # An entry's own value for a key wins (google sets WHO, not the identity keys, so it gets them all).
    assert servers["google"]["env"] == {"TOKEN": SECRET, "WHO": "main", **identity}
    paths = ("CLAUB_WORKSPACE", "CLAUB_TOPIC_DIR", "CLAUB_TOP_DIR")
    assert {k: process._env()[k] for k in paths} == {k: identity[k] for k in paths}
    assert process.workspace == ws and (ws / "topics" / child.folder).is_dir()
    coach = _mcp_files(runtime.builder.build_process("coach", "c_y"))[0]["mcpServers"]
    assert "env" not in coach["steam"]  # http servers have no environment


def test_an_entrys_own_identity_value_is_kept() -> None:
    result = granted({"x": {"type": "stdio", "command": "x", "env": {"CLAUB_AGENT_NAME": "fixed"}}}, None, {},
                     identity={"CLAUB_AGENT_NAME": "main", "CLAUB_TOPIC_ID": "t_1"})
    assert result.servers["x"]["env"] == {"CLAUB_AGENT_NAME": "fixed", "CLAUB_TOPIC_ID": "t_1"}


def test_a_missing_reference_is_warned_about_once_per_server(caplog) -> None:
    """Review S7: empty with a warning, once per server and bot start, not at every process start."""
    import logging
    from claude_assistant import grants as module
    module.forget_warnings()
    definitions = {"a": {"type": "stdio", "command": "a", "env": {"X": "${GONE_ONE}", "Y": "${GONE_TWO}"}},
                   "b": {"type": "stdio", "command": "b", "env": {"X": "${GONE_ONE}"}}}
    with caplog.at_level(logging.WARNING, logger="claude_assistant.grants"):
        for _ in range(3):
            result = granted(definitions, None, {})
    assert result.servers["a"]["env"] == {"X": "", "Y": ""}
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 2 and any("mcp_servers.a" in w for w in warnings) and any("mcp_servers.b" in w for w in warnings)
    assert "GONE_ONE" in warnings[0] and "GONE_TWO" in warnings[0]


# --- The user's own MCP servers (host config): allowed unless a topic narrows them ---

PW = "plugin_playwright_playwright"


def test_tool_server_normalises_names() -> None:
    """Review Focus 3: tool names carry a server's name with every character outside [A-Za-z0-9_-] as _."""
    assert tool_server("plugin:playwright:playwright") == PW
    assert tool_server("home-assistant") == "home-assistant" and tool_server("a.b c") == "a_b_c"


def test_an_unnamed_reported_server_is_allowed_by_default() -> None:
    """A new top-level topic's ``grants: {}`` adds no rule for a server of the user's own config."""
    for grants in ({}, None):
        result = granted({}, grants, {}, known={PW: ["browser_click"]}, reported={PW})
        assert result.servers == {} and result.denied_tools == []
        assert not any(PW in rule for rule in result.allowed_tools)


def test_a_reported_server_narrowed_to_nothing_is_denied_whole() -> None:
    result = granted({}, {PW: []}, {}, known={PW: ["browser_click"]}, reported={PW})
    assert result.denied_tools == [f"mcp__{PW}"] and not any(PW in rule for rule in result.allowed_tools)
    assert PW in result.narrowed


def test_a_partly_granted_reported_server_denies_the_rest() -> None:
    result = granted({}, {PW: ["browser_click"]}, {}, known={PW: ["browser_click", "browser_type"]}, reported={PW})
    assert result.denied_tools == [f"mcp__{PW}__browser_type"]
    assert not any(PW in rule for rule in result.allowed_tools)  # the user's own rules give the allows
    assert PW in result.narrowed


def test_a_reported_server_granted_whole_gets_no_rule() -> None:
    result = granted({}, {PW: ["*"]}, {}, known={PW: ["browser_click"]}, reported={PW})
    assert result.denied_tools == [] and not any(PW in rule for rule in result.allowed_tools)
    assert PW not in result.narrowed


def test_a_claub_server_granted_nothing_is_not_there() -> None:
    """``[]`` (what the web app writes when every tool is unchecked) of a server Claub defines: not granted."""
    result = granted({"a": {"command": "a"}}, {"a": []}, {}, known={"a": ["x"]})
    assert result.servers == {} and result.allowed_tools == [] and result.denied_tools == []


def test_a_revoked_user_server_is_denied_in_the_process(runtime: AgentRuntime) -> None:
    store = runtime.store
    store.topics.learn_tools({PW: ["browser_click"]}, reported={PW})
    argv = runtime.builder.build_process("main", "c_1")._build_command(None)
    assert not any(PW in arg for arg in argv)
    assert PW in runtime.builder.server_names("main")
    store.topics.revoke(store.topics.id_of("main"), PW, actor="test")
    argv = runtime.builder.build_process("main", "c_1")._build_command(None)
    assert f"mcp__{PW}" in argv[argv.index("--disallowedTools") + 1:]
