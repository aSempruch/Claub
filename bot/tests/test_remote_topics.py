"""Machine topics: a topic whose processes run ``claude`` on another machine over ssh (``claub.yaml`` ``machines``).

Nothing here starts a real ``claude`` or ``ssh``.
"""
from __future__ import annotations

import json
import logging
import os
import select
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_assistant.acp_process import acp_mcp_servers
from claude_assistant.claude_process import AgentProcess, ConfigurationError
from claude_assistant.remote import REMOTE_PORTS, Remote, remote_command, ssh_env
from claude_assistant import browser
from claude_assistant.machines import reset_run_dir, run_dir
from tests.test_claub_runtime import CLAUB_ADDS, HOME, HOST, USER_ENV, WORK, _instance, _shape, _user_env

SSH_PREFIX = ['ssh', '-F', None, '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes',
              '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3', '-R', None, 'playground', '--']
STDIO = {'local': {'transport': 'stdio', 'command': '/app/mcps/local/run', 'args': ['--x']}}


def _remote(runtime, topic='research', host='playground', ssh_config=True):
    """Make *topic*'s top-level topic the machine ``box`` on *host*, with the instance's ssh config there (or not)."""
    topics = runtime.store.topics
    top = topics.resolve(topics.id_of(topic)).top
    runtime.config.machines['box'] = {'host': host, 'title': top.title}
    runtime.store.db.execute('UPDATE topics SET machine=? WHERE id=?', ('box', top.id))
    if ssh_config:
        runtime.layout.ssh_config.parent.mkdir(parents=True, exist_ok=True)
        runtime.layout.ssh_config.write_text('Host playground\n  HostName 10.0.0.2\n')


def _split(cmd):
    """The ssh argv, and the remote shell string parsed back into words."""
    assert len(cmd) == len(SSH_PREFIX) + 1
    for want, got in zip(SSH_PREFIX, cmd):
        assert want is None or want == got, cmd
    return shlex.split(cmd[-1])


def _local(runtime, topic='research'):
    """Make *topic*'s top-level topic an agent's again."""
    topics = runtime.store.topics
    runtime.store.db.execute('UPDATE topics SET machine=NULL WHERE id=?', (topics.resolve(topics.id_of(topic)).top.id,))


# --- The machine ---

def test_the_machine_holds_for_the_whole_tree_and_restarts_the_process(tmp_path):
    runtime, conv, *_ = _instance(tmp_path, HOST)
    before = runtime.builder.fingerprint('research', conv)
    assert runtime.settings_for('research', conv).machine is None
    _remote(runtime)
    # The conversation is in research's child Prep: it is in research's machine.
    assert runtime.settings_for('research', conv).machine == 'box'
    assert runtime.builder.machine_host(runtime.settings_for('research', conv)) == 'playground'
    assert runtime.builder.fingerprint('research', conv) != before
    assert runtime.builder.fingerprint('research', conv)[-1] == 'box'
    _local(runtime)
    assert runtime.builder.fingerprint('research', conv) == before


def test_a_machine_claub_yaml_no_longer_names_fails_the_turn_naming_it(tmp_path):
    runtime, conv, *_ = _instance(tmp_path, HOST)
    _remote(runtime)
    del runtime.config.machines['box']
    with pytest.raises(ConfigurationError, match="'box'"):
        runtime.builder.build_process('research', conv)


# --- The command ---

def test_the_remote_command_is_one_quoted_string_that_survives_the_remote_shell():
    remote = Remote('playground', Path('/claub/remote/ssh_config'), 19401, 9400)
    env = {'CLAUB_TOPIC_DIR': "/claub/workspace/topics/it's a dir", 'CLAUB_AGENT_NAME': 'research'}
    argv = ['claude', '--append-system-prompt-file', '/tmp/a b/"x".md', '--setting', '', '--model', 'opus']
    cmd = remote_command(remote, Path('/root/my play'), env, argv)
    assert cmd[:3] == ['ssh', '-F', '/claub/remote/ssh_config'] and '-t' not in cmd and '-tt' not in cmd
    assert cmd[cmd.index('-R') + 1] == '19401:127.0.0.1:9400'
    assert _split(cmd) == ['cd', '/root/my play', '&&', 'exec', 'env', 'CLAUB_AGENT_NAME=research',
                           "CLAUB_TOPIC_DIR=/claub/workspace/topics/it's a dir",
                           'setpriv', '--pdeathsig', 'TERM', *argv]


@pytest.mark.skipif(shutil.which('setpriv') is None, reason='needs setpriv (util-linux)')
def test_the_remote_claude_is_ended_when_its_ssh_session_is(tmp_path):
    """No tty, so nothing signals the remote command when the connection goes, and a claude mid-turn ignores its
    stdin's EOF. Here a shell stands in for sshd's session process: when it is killed, the command it started with
    the remote script gets SIGTERM (without ``setpriv --pdeathsig`` it would run on). The command holds the write
    end of a pipe, so its end is the pipe's EOF."""
    remote = Remote('playground', Path('/claub/remote/ssh_config'), 19401, 9400)
    script = remote_command(remote, tmp_path, {}, ['sleep', '300'])[-1]
    started = tmp_path / 'started'
    inner = f'touch {shlex.quote(str(started))}; {script}'
    read_end, write_end = os.pipe()
    # The session runs the script in a child shell, which the script's exec turns into the command, and waits.
    session = subprocess.Popen(['sh', '-c', f'sh -c {shlex.quote(inner)} & wait'],
                               pass_fds=(write_end,), start_new_session=True)
    os.close(write_end)
    try:
        deadline = time.monotonic() + 10
        while not started.exists():
            assert time.monotonic() < deadline, 'the command never started'
            time.sleep(0.05)
        time.sleep(0.5)  # the exec chain reaches sleep
        assert not select.select([read_end], [], [], 0)[0], 'the command ended by itself'
        session.kill()
        session.wait()
        assert select.select([read_end], [], [], 10)[0], 'the command outlived its session'
        assert os.read(read_end, 1) == b''
    finally:
        os.close(read_end)
        try:
            os.killpg(session.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_the_ssh_child_gets_only_what_ssh_needs():
    environ = {**USER_ENV, 'USER': 'root', 'LOGNAME': 'root', 'CLAUDE_CODE_OAUTH_TOKEN': 'sk-secret'}
    assert ssh_env(environ) == {'PATH': USER_ENV['PATH'], 'HOME': USER_ENV['HOME'], 'USER': 'root', 'LOGNAME': 'root'}


def _without_browser_output(cmd):
    """*cmd* without the browser output's --add-dir, which only a local process has (when it exists here)."""
    out, skip = [], False
    for index, arg in enumerate(cmd):
        if skip:
            skip = False
            continue
        if arg == '--add-dir' and index + 1 < len(cmd) and cmd[index + 1] == str(browser.OUTPUT_DIR):
            skip = True
            continue
        out.append(arg)
    return out


@pytest.mark.parametrize('name,keys,extra', [('host', HOST, {}), ('home', None, HOME)])
def test_a_remote_process_runs_claude_over_ssh_as_a_host_config_process_would(tmp_path, name, keys, extra):
    """The remote claude's argv is a local host-config process's (permission mode auto), whatever the instance's
    mode, with the harness servers at its remote port."""
    runtime, conv, compiled, workspace, (research, prep) = _instance(tmp_path, keys, **extra)
    _remote(runtime)
    process = runtime.builder.build_process('research', conv)
    assert process.host_config and process.permission_mode == 'auto' and process.remote.port == REMOTE_PORTS[0]
    # Its machine runs on the same subscription: its usage feeds the meter too.
    assert process.on_rate_limit == runtime.usage.observe
    cmd, cwd, env = process._spawn('session-1')
    # The ssh runs here in the workspace; claude there starts in the topic's own folder (the workspace is
    # read-only on a machine).
    folder = runtime.layout.machine_dir('box') / 'topics' / prep.name
    assert cwd == workspace and process.cwd == folder
    words = _split(cmd)
    assert cmd[cmd.index('-R') + 1] == f'{REMOTE_PORTS[0]}:127.0.0.1:9400'
    assert words[:5] == ['cd', str(folder), '&&', 'exec', 'env']
    claude = words[words.index('claude'):]
    for flag in ('--settings', '--setting-sources', '--tools', '--strict-mcp-config'):
        assert flag not in claude
    harness = json.loads(process._private_files['mcp'].read_text())['mcpServers']
    assert {entry['url'].split('/')[2] for entry in harness.values()} == {f'127.0.0.1:{REMOTE_PORTS[0]}'}
    # Its topic folders are its machine's (--add-dir); the local process's are the workspace's.
    machine_topics, local_topics = str(runtime.layout.machine_dir('box') / 'topics'), str(workspace / 'topics')
    # Its private files and skills are in its machine's run folder; the local process's in the snapshot.
    run = run_dir(compiled, 'box')
    remote_shape = [w.replace(machine_topics, local_topics) for w in _shape(claude, run)]
    remote_shape = [w.replace(str(run), str(compiled)) for w in remote_shape]
    process.discard_private_files()
    # The same conversation as a local process on the user's own config (the home instance turned host).
    _local(runtime)
    (compiled / '.claub-generated').unlink(missing_ok=True)
    local = runtime.builder.build_process('research', conv)
    assert local.remote is None and local.host_config
    assert local.on_rate_limit == runtime.usage.observe
    local_shape = _without_browser_output(_shape(local._build_command('session-1'), compiled))
    mode = local_shape.index('--permission-mode') + 1
    assert local_shape[mode] == ('auto' if name == 'host' else 'acceptEdits')
    local_shape[mode] = 'auto'
    # Only a machine's topics may deploy Claub, so only they get what waits for its restart.
    assert 'mcp__restart__*' not in local_shape
    remote_shape.remove('mcp__restart__*')
    assert local_shape == remote_shape
    local_harness = json.loads(local._private_files['mcp'].read_text())['mcpServers']
    assert set(harness) - set(local_harness) == {'restart'}
    assert {entry['url'].split('/')[2] for entry in local_harness.values()} == {'127.0.0.1:9400'}
    local.discard_private_files()


def test_a_remote_process_sends_only_claubs_names_and_no_secret_or_path(tmp_path, monkeypatch):
    _user_env(monkeypatch)
    monkeypatch.setenv('CLAUDE_CODE_OAUTH_TOKEN', 'sk-secret')
    monkeypatch.setenv('USER', 'root')
    runtime, conv, *_ = _instance(tmp_path, WORK, compact_pct=50)  # pass_env: ["*"]
    _remote(runtime)
    process = runtime.builder.build_process('research', conv)
    cmd, _, env = process._spawn(None)
    words = _split(cmd)
    assignments = dict(word.split('=', 1) for word in words[words.index('env') + 1:words.index('setpriv')])
    assert set(assignments) == CLAUB_ADDS | {'CLAUDE_AUTOCOMPACT_PCT_OVERRIDE'}
    assert 'sk-secret' not in cmd[-1] and USER_ENV['PATH'] not in cmd[-1]
    assert set(env) <= {'PATH', 'HOME', 'USER', 'LOGNAME'} and 'CLAUDE_CODE_OAUTH_TOKEN' not in env
    process.discard_private_files()


def test_a_remote_process_keeps_its_files_in_its_machines_run_folder(tmp_path):
    """The machine mounts only its run folder of Claub's temporary files: its process's private files and the
    skills are there, and nothing it is handed is in the snapshot, beside other processes' secrets."""
    runtime, conv, compiled, *_ = _instance(tmp_path, HOST)
    run = run_dir(compiled, 'box')
    run.mkdir(parents=True)
    (run / 'granted-old.json').write_text('{"secret": "left by an earlier run"}')
    _remote(runtime)
    process = runtime.builder.build_process('research', conv)
    cmd, *_ = process._spawn('session-1')
    assert not (run / 'granted-old.json').exists()
    assert process._private_files and all(path.parent == run for path in process._private_files.values())
    assert sorted(p.name for p in (run / 'skills').iterdir()) == sorted(p.name for p in (compiled / 'skills').iterdir())
    assert str(compiled) + '/' not in cmd[-1].replace(str(run) + '/', '')
    # Another process of the machine leaves the first one's files alone.
    other = runtime.builder.build_process('research', conv)
    other._spawn('session-2')
    assert all(path.exists() for path in process._private_files.values())
    process.discard_private_files()
    other.discard_private_files()


def test_reset_run_dir_empties_the_folder_but_keeps_it(tmp_path):
    """The machine's mount holds on to the folder itself, so a reset never replaces it."""
    compiled = tmp_path / 'compiled'
    (compiled / 'skills' / 'one').mkdir(parents=True)
    (compiled / 'skills' / 'one' / 'SKILL.md').write_text('x')
    run = reset_run_dir(compiled, 'box')
    inode = run.stat().st_ino
    (run / 'mcp-a.json').write_text('secret')
    (run / 'sub').mkdir()
    again = reset_run_dir(compiled, 'box')
    assert again == run and run.stat().st_ino == inode
    assert sorted(p.name for p in run.iterdir()) == ['skills']
    assert (run / 'skills' / 'one' / 'SKILL.md').read_text() == 'x'
    assert run.stat().st_mode & 0o777 == 0o700


def test_local_processes_keep_their_command_and_environment(tmp_path, monkeypatch):
    """No remote: the spawn is claude itself, in its directory, with the environment ``_env`` pins."""
    _user_env(monkeypatch)
    for name, (keys, extra) in {'home': (None, HOME), 'host': (WORK, {})}.items():
        runtime, conv, _, workspace, _ = _instance(tmp_path / name, keys, **extra)
        process = runtime.builder.build_process('research', conv)
        assert process.remote is None and process.host_config == (name == 'host')
        cmd, cwd, env = process._spawn('session-1')
        assert cmd[0] == 'claude' and cwd == workspace and env == process._env()
        process.discard_private_files()


# --- The runtime ---

def test_each_remote_process_gets_its_own_port_and_frees_it(tmp_path):
    runtime, conv, *_ = _instance(tmp_path, HOST)
    _remote(runtime)
    other = runtime.new_conversation('research', 'chat', topic_id=runtime.store.topics.id_of('research'))
    first, second = runtime.builder.build_process('research', conv), runtime.builder.build_process('research', other)
    assert (first.remote.port, second.remote.port) == (REMOTE_PORTS[0], REMOTE_PORTS[0] + 1)
    assert runtime.builder.build_process('main', runtime.new_conversation('main', 'chat')).remote is None
    first.discard_private_files()  # stopped, killed, failed to start, or found dead
    third = runtime.builder.build_process('research', conv)
    assert third.remote.port == REMOTE_PORTS[0]
    second._process = MagicMock(returncode=255)  # its ssh ended by itself
    assert runtime.builder.build_process('research', other).remote.port == REMOTE_PORTS[0] + 1
    third._process = MagicMock(returncode=None)  # running: still held
    assert runtime.builder.build_process('research', other).remote.port == REMOTE_PORTS[0] + 2


def test_a_remote_process_gets_no_stdio_server(tmp_path, caplog):
    runtime, conv, *_ = _instance(tmp_path, HOST, mcp_servers={
        'demo': {'transport': 'http', 'url': 'https://mcp.example/mcp'}, **STDIO})
    local = runtime.builder.build_process('research', conv)
    assert set(local.granted_mcp['mcpServers']) == {'demo', 'local'} and 'mcp__local__*' in local.allowed_tools_additional
    _remote(runtime)
    with caplog.at_level(logging.INFO, logger='claude_assistant.process_builder'):
        remote = runtime.builder.build_process('research', conv)
    assert set(remote.granted_mcp['mcpServers']) == {'demo'}
    assert 'mcp__local__*' not in remote.allowed_tools_additional and 'mcp__demo__*' in remote.allowed_tools_additional
    assert 'local' not in remote.mcp_servers_allowed
    assert any('not passing its stdio servers local' in r.getMessage() for r in caplog.records)
    for process in (local, remote):
        process.discard_private_files()


def test_machine_servers_are_opt_in_and_follow_the_backend(tmp_path):
    runtime, conv, *_ = _instance(tmp_path, HOST, mcp_servers=STDIO, machines={
        'box': {'host': 'playground', 'mcp_servers': {
            'example': {'transport': 'stdio', 'command': '/usr/local/bin/example-mcp',
                        'env': {'ENDPOINT': '${CLAUB_SECRET_URL}'}},
        }},
        'other': {'host': 'other'},
    })
    machine_config = runtime.config.machines.copy()
    _remote(runtime)
    runtime.config.machines.update(machine_config)
    topics = runtime.store.topics
    topics.set_setting(topics.id_of('research'), 'grants', {'local': ['*']}, actor='test')
    assert 'example' in runtime.builder.server_names('box')
    assert 'example' not in runtime.builder.server_names('other')
    assert 'example' not in runtime.builder.server_names(None)

    claude = runtime.builder.build_process('research', conv)
    claude._spawn(None)
    config = json.loads(claude._private_files['granted'].read_text())
    server, = config['mcpServers'].values()
    assert server['command'] == '/usr/local/bin/example-mcp'
    assert server['env']['ENDPOINT'] == f'http://127.0.0.1:{claude.remote.port}/secret/{conv}'

    runtime.store.conversations.set_model_override(conv, 'gpt-6-luna')
    codex = runtime.builder.build_process('research', conv)
    server, = acp_mcp_servers(codex.granted_mcp, None)
    assert codex.backend == 'codex'
    assert server['name'] == 'example' and server['command'] == '/usr/local/bin/example-mcp'
    assert {'name': 'ENDPOINT', 'value': f'http://127.0.0.1:{codex.remote.port}/secret/{conv}'} in server['env']

    child = runtime.settings_for('research', conv).topic.id
    assert topics.resolve_sourced(child)['grants'].value['example'] == ['*']
    assert topics.revoke(child, 'example', actor='test')['example'] == []
    revoked = runtime.builder.build_process('research', conv)
    assert revoked.granted_mcp is None
    topics.set_setting(child, 'grants', None, actor='test')

    _local(runtime)
    local = runtime.builder.build_process('research', conv)
    assert set(local.granted_mcp['mcpServers']) == {'local'}
    for process in (claude, codex, revoked, local):
        process.discard_private_files()


def test_a_remote_start_dir_is_not_checked_here(tmp_path):
    runtime, conv, _, workspace, _ = _instance(tmp_path, HOST)
    topics = runtime.store.topics
    topics.set_setting(topics.id_of('research'), 'start_dir', '/remote-only/play', actor='test')
    with pytest.raises(ConfigurationError, match='/remote-only/play does not exist'):
        runtime.builder.build_process('research', conv)
    _remote(runtime)
    process = runtime.builder.build_process('research', conv)
    cmd, cwd, _ = process._spawn(None)
    assert process.cwd == Path('/remote-only/play') and cwd == workspace
    assert _split(cmd)[:2] == ['cd', '/remote-only/play']
    process.discard_private_files()


def test_a_remote_topic_without_the_ssh_config_fails_naming_it(tmp_path):
    runtime, conv, *_ = _instance(tmp_path, HOST)
    _remote(runtime, ssh_config=False)
    with pytest.raises(ConfigurationError, match=str(runtime.layout.ssh_config)):
        runtime.builder.build_process('research', conv)
    assert runtime.builder._remote_ports == {}


def test_a_remote_process_on_generated_config_teaches_only_the_servers_claub_gave_it(tmp_path):
    """Its machine's own servers are no user's own of a generated-config instance: they never become grant entries
    or deny rules there. On a host-config instance they are reported like any user's own."""
    for name, (keys, extra) in {'home': (None, HOME), 'host': (HOST, {})}.items():
        runtime, conv, *_ = _instance(tmp_path / name, keys, **extra)
        _remote(runtime)
        process = runtime.builder.build_process('research', conv)
        process.on_tools({'demo': ['ask'], 'theirs': ['peek']}, frozenset({'theirs'}), {})
        topics = runtime.store.topics
        if name == 'home':
            assert topics.reported() == frozenset() and set(topics.known_tools()) == {'demo'}
        else:
            assert topics.reported() == {'theirs'} and set(topics.known_tools()) == {'demo', 'theirs'}
        process.discard_private_files()


@pytest.mark.asyncio
async def test_a_remote_process_that_ended_says_what_ssh_said(tmp_path):
    process = AgentProcess(workspace=tmp_path, remote=Remote('playground', tmp_path / 'ssh_config', 19400, 9400))
    process._process = MagicMock(returncode=1, wait=AsyncMock(return_value=1))
    process._stderr_tail = ['bash: line 1: cd: /remote-only/play: No such file or directory']
    error = await process._ended('Claude process ended unexpectedly')
    assert str(error) == ('Claude process ended unexpectedly (ssh to playground exited 1: '
                          'bash: line 1: cd: /remote-only/play: No such file or directory)')
    local = AgentProcess(workspace=tmp_path)
    local._process = process._process
    assert str(await local._ended('Claude process ended unexpectedly')) == 'Claude process ended unexpectedly'


# --- The app protocol ---

@pytest.fixture
def h(tmp_path, monkeypatch):
    from tests.fakes import V2Harness
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _machine_topic(h):
    """Make h's topic the machine ``box``."""
    h.app.core.runtime.config.machines['box'] = {'host': 'playground', 'title': 'Box'}
    h.store.db.execute('UPDATE topics SET machine=? WHERE id=?', ('box', h.topic()))


def test_a_machine_topics_start_dir_is_on_its_machine(h, tmp_path):
    child = h.post('/topics', {'parent_id': h.topic(), 'title': 'Play'}).json()
    path = f"/app/v2/topics/{child['id']}"
    r = h.client.patch(path, headers=h.headers, json={'settings': {'start_dir': '/remote-only/play'}})
    assert r.status_code == 400 and r.json()['details']['key'] == 'start_dir'
    _machine_topic(h)
    r = h.client.patch(path, headers=h.headers, json={'settings': {'start_dir': '/remote-only/play'}})
    assert r.status_code == 200 and r.json()['settings'] == {'start_dir': '/remote-only/play'}
    assert r.json()['machine'] == 'box'
    r = h.post('/topics', {'parent_id': child['id'], 'title': 'Deeper', 'settings': {'start_dir': '/root/deeper'}})
    assert r.status_code == 201 and r.json()['machine'] == 'box', r.text
    # system and remote are no settings any more.
    for key, value in (('remote', 'playground'), ('system', True)):
        r = h.client.patch(path, headers=h.headers, json={'settings': {key: value}})
        assert r.status_code == 400 and r.json()['details']['key'] == key


def test_a_new_conversation_in_a_machine_topic_may_start_in_a_directory_only_there(h):
    import uuid
    _machine_topic(h)
    r = h.post('/conversations', {'topic_id': h.topic(), 'client_id': str(uuid.uuid4()), 'text': 'x',
                                  'start_dir': '/remote-only/play'})
    assert r.status_code == 201, r.text
    assert h.store.conversations.get(r.json()['conversation']['id']).start_dir == '/remote-only/play'


@pytest.mark.asyncio
@pytest.mark.parametrize('remote', [False, True])
async def test_only_a_local_turn_has_an_overall_cap(tmp_path, monkeypatch, remote):
    """A remote turn may run past ``TURN_TIMEOUT`` (a long Android turn was restarted mid-work, 2026-11-26)."""
    import asyncio
    from claude_assistant import claude_process
    from claude_assistant.turn_events import TurnResult
    monkeypatch.setattr(claude_process, 'TURN_TIMEOUT', 0.05)
    process = AgentProcess(workspace=tmp_path, remote=Remote('playground', tmp_path / 'ssh_config', 19400, 9400)
                           if remote else None)
    process._process = MagicMock(returncode=None, stdin=MagicMock(drain=AsyncMock()))
    process._ready.set()
    seen = {}

    async def slow_turn(inactivity_timeout, on_event, expect=None):
        seen['inactivity'] = inactivity_timeout
        await asyncio.sleep(0.2)
        return TurnResult(text='done')
    monkeypatch.setattr(process, '_read_until_result', slow_turn)
    if remote:
        assert (await process.send_message('hi')).text == 'done'
    else:
        with pytest.raises(claude_process.TurnTimedOut, match='did not finish its turn within'):
            await process.send_message('hi')
    assert seen['inactivity'] == 300
