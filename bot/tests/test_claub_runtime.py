"""claub.yaml must reach the Claude process without workspace mutation."""
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from claude_assistant.config import load_config
from claude_assistant.process_builder import build_agent_process
from claude_assistant.instance import _resolve_paths


def test_new_config_resolves_to_private_runtime_without_changing_instance(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    config.mkdir()
    source = config / 'claub.yaml'
    source.write_text('version: 1\nmodel: sonnet\n')
    monkeypatch.setenv('CLAUB_HOME', str(tmp_path))
    home, config_dir = _resolve_paths()
    assert home == tmp_path
    assert config_dir != config
    assert load_config(config_dir / 'agents.yaml').model == 'sonnet'
    assert set(tmp_path.rglob('*')) == {config, source}
    assert config_dir.stat().st_mode & 0o077 == 0


def test_claubs_own_temp_files_go_to_claub_tmpdir_and_the_clis_keep_their_tmpdir(tmp_path, monkeypatch):
    """Claub keeps its config snapshot (with the private MCP files) under CLAUB_TMPDIR without
    setting TMPDIR, which every `claude` it starts would then see."""
    import os
    import tempfile
    from claude_assistant.main import use_claub_tmpdir
    monkeypatch.setattr(tempfile, 'tempdir', None)
    monkeypatch.setenv('TMPDIR', str(tmp_path / 'system'))
    (tmp_path / 'system').mkdir()
    monkeypatch.delenv('CLAUB_TMPDIR', raising=False)
    use_claub_tmpdir()
    assert tempfile.gettempdir() == str(tmp_path / 'system')
    monkeypatch.setattr(tempfile, 'tempdir', None)
    private = tmp_path / 'home' / 'tmp'
    private.mkdir(parents=True)
    monkeypatch.setenv('CLAUB_TMPDIR', str(private))
    use_claub_tmpdir()
    assert tempfile.gettempdir() == str(private) and os.environ['TMPDIR'] == str(tmp_path / 'system')
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'claub.yaml').write_text('version: 1\n')
    monkeypatch.setenv('CLAUB_HOME', str(tmp_path))
    _, config_dir = _resolve_paths()
    assert config_dir.parent == private


def test_invalid_claub_yaml_is_an_error(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    config.mkdir()
    (config / 'claub.yaml').write_text('version: 999\n')
    monkeypatch.setenv('CLAUB_HOME', str(tmp_path))
    with pytest.raises(ValueError):
        _resolve_paths()


def test_missing_claub_yaml_is_an_error(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    config.mkdir()
    (config / 'agents.yaml').write_text('{}\n')
    monkeypatch.setenv('CLAUB_HOME', str(tmp_path))
    with pytest.raises(FileNotFoundError, match='claub.yaml'):
        _resolve_paths()


def test_managed_process_consumes_generated_settings_and_instructions(tmp_path):
    config = tmp_path / 'runtime'
    config.mkdir()
    (config / '.claub-generated').touch()
    (config / 'agents.yaml').write_text('{}\n')
    (config / 'settings.json').write_text(json.dumps({'permissions': {'allow': ['Read'], 'deny': ['Write', 'Edit']}}))
    (config / 'CLAUDE.md').write_text('GLOBAL_NEUTRAL_INSTRUCTIONS')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'TOPIC.md').write_text('WORKSPACE_NEUTRAL_INSTRUCTIONS')
    before = list(workspace.iterdir())
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config / 'agents.yaml'), config_dir=config,
        mcp_configs=[], disallowed_skills=[])
    cmd = process._build_command(None)
    settings = json.loads(cmd[cmd.index('--settings') + 1])
    assert settings['permissions']['deny'][:2] == ['Write', 'Edit']
    assert cmd[cmd.index('--setting-sources') + 1] == ''
    assert '--strict-mcp-config' in cmd
    assert 'Bash' not in cmd[cmd.index('--tools') + 1].split(',')
    assert 'Agent' not in cmd[cmd.index('--tools') + 1].split(',')
    instructions = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert instructions.startswith('You are a persistent Claub assistant.')
    assert 'GLOBAL_NEUTRAL_INSTRUCTIONS' in instructions
    assert 'WORKSPACE_NEUTRAL_INSTRUCTIONS' in instructions
    assert list(workspace.iterdir()) == before


@pytest.mark.parametrize(('to', 'code'), [
    ('a0123456789abcdef', 0), ('shopping-assistant', 2), ('a0123456789abcdef\n', 2), ('main', 2), ('*', 2),
    ('uds:/tmp/x.sock', 2), (None, 2)])
def test_an_agent_messages_only_its_own_subagents(tmp_path, to, code):
    """The CLI's SendMessage reaches the container's other agents too: the hook in the settings refuses them."""
    runtime, conv, _, _, _ = _instance(tmp_path, **HOME)
    process = runtime.builder.build_process('research', conv)
    cmd = process._build_command(None)
    settings = json.loads(cmd[cmd.index('--settings') + 1])
    [hook] = [h for h in settings['hooks']['PreToolUse'] if h['matcher'] == '^SendMessage$']
    done = subprocess.run(hook['hooks'][0]['command'], shell=True, text=True, capture_output=True,
                          input=json.dumps({'tool_name': 'SendMessage', 'tool_input': {'to': to, 'message': 'hi'}}))
    assert done.returncode == code
    process.discard_private_files()


@pytest.mark.parametrize('enabled', [False, True])
def test_claude_delegation_follows_tools_delegation(tmp_path, enabled):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'claub.yaml').write_text(yaml.safe_dump({
        'version': 1, 'tools': {'delegation': enabled}}))
    generated = compile_config(source, tmp_path / 'runtime')
    config = generated.parent
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(generated), config_dir=config,
        mcp_configs=[], disallowed_skills=[])
    cmd = process._build_command(None)
    tools = cmd[cmd.index('--tools') + 1].split(',')
    assert ('Agent' in tools) is enabled
    assert 'Bash' not in tools
    permissions = json.loads(cmd[cmd.index('--settings') + 1])['permissions']
    assert ('Agent' in permissions['allow']) is enabled
    assert ('Agent' in permissions['deny']) is not enabled
    for tool in ('SendMessage', 'TaskStop'):
        assert (tool in tools) is enabled
        assert (tool in permissions['allow']) is enabled
    instructions = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert ('native delegation are unavailable' in instructions) is not enabled


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [False, True])
async def test_saved_subagents_are_indexed_in_prompt_not_claude_agents_flag(tmp_path, enabled):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'claub.yaml').write_text(yaml.safe_dump({
        'version': 1, 'tools': {'delegation': enabled}}))
    generated = compile_config(source, tmp_path / 'runtime')
    workspace = tmp_path / 'workspace'
    authored = workspace / 'subagents'
    authored.mkdir(parents=True)
    (authored / 'intel.md').write_text(
        '---\nname: intel\ndescription: Research\nmodel: opus\ntools: WebSearch, Read\n---\n'
        + 'Research hard. ' * 100)
    (authored / 'broken.md').write_text('no frontmatter')
    for skill in ('method', 'secret'):
        (workspace / 'skills' / skill).mkdir(parents=True)
        (workspace / 'skills' / skill / 'SKILL.md').write_text(f'---\nname: {skill}\n---\n')
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(generated), config_dir=generated.parent, mcp_configs=[],
        disallowed_skills=['secret'])
    cmd = process._build_command(None)
    assert max(len(arg.encode()) for arg in cmd) < 128 * 1024
    assert '--agent' not in cmd and '--agents' not in cmd
    prompt = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert '## Subagents' in prompt and '- intel (model: opus): Research' in prompt
    assert 'broken' not in prompt
    assert f"- method: (no description) ({workspace / 'skills/method/SKILL.md'})" in prompt
    assert 'secret' not in prompt
    await process.stop()

    # When built as a saved subagent with narrowed tools, --tools is narrowed and ## Subagents is omitted.
    sub_proc = build_agent_process(name='main', workspace=workspace,
        config=load_config(generated), config_dir=generated.parent, mcp_configs=[],
        disallowed_skills=['secret'], include_subagents=False, subagent_tools=('WebSearch', 'Read', 'Bash'))
    sub_cmd = sub_proc._build_command(None)
    assert sub_cmd[sub_cmd.index('--tools') + 1] == 'Read,WebSearch'  # Bash never widened on managed config
    sub_prompt = Path(sub_cmd[sub_cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert '## Subagents' not in sub_prompt
    await sub_proc.stop()


@pytest.mark.asyncio
async def test_claude_instructions_larger_than_one_argv_string_go_through_a_file(tmp_path):
    # Linux caps each argv string at 128 KiB (MAX_ARG_STRLEN); a long
    # CLAUDE.md and several skills passed that and exec failed with E2BIG.
    config = tmp_path / 'runtime'
    config.mkdir(mode=0o700)
    (config / '.claub-generated').touch()
    (config / 'agents.yaml').write_text('{}\n')
    (config / 'settings.json').write_text(json.dumps({'permissions': {'allow': [], 'deny': []}}))
    (config / 'CLAUDE.md').write_text('LARGE_INSTRUCTIONS ' + 'x' * 200_000)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config / 'agents.yaml'), config_dir=config,
        mcp_configs=[], disallowed_skills=[], keep_whole=True)
    cmd = process._build_command(None)
    assert max(len(arg.encode()) for arg in cmd) < 128 * 1024
    assert '--append-system-prompt' not in cmd
    path = Path(cmd[cmd.index('--append-system-prompt-file') + 1])
    # keep-whole puts the instructions in whole (only warned about over 16 KB).
    assert 'LARGE_INSTRUCTIONS ' + 'x' * 200_000 in path.read_text() and 'cut here' not in path.read_text()
    assert path.parent == config
    assert path.stat().st_mode & 0o077 == 0
    assert process._build_command(None) == cmd
    await process.stop()
    assert not path.exists()


def test_claude_file_denies_anchor_at_the_workspaces_topics_not_generated_config(tmp_path):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'claub.yaml').write_text(yaml.safe_dump({
        'version': 1, 'files': {'deny': ['private/**']}
    }))
    config_path = compile_config(source, tmp_path / 'runtime')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config_path), config_dir=config_path.parent,
        mcp_configs=[], disallowed_skills=[])
    cmd = process._build_command(None)
    value = cmd[cmd.index('--settings') + 1]
    settings = json.loads(value if value.startswith('{') else Path(value).read_text())
    denied = settings['permissions']['deny']
    for tool in ['Read', 'Write', 'Edit', 'Glob', 'Grep']:
        assert f'{tool}(/{workspace.resolve().as_posix()}/topics/*/private/**)' in denied
        assert f'{tool}(/private/**)' not in denied


def test_claude_file_tools_never_write_git_dirs(tmp_path):
    """A written .git/config could make the git MCP's git run a program as
    root in the bot container (core.fsmonitor, filters, aliases)."""
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'claub.yaml').write_text(yaml.safe_dump({
        'version': 1,
    }))
    config_path = compile_config(source, tmp_path / 'runtime')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config_path), config_dir=config_path.parent,
        mcp_configs=[], disallowed_skills=[])
    cmd = process._build_command(None)
    value = cmd[cmd.index('--settings') + 1]
    settings = json.loads(value if value.startswith('{') else Path(value).read_text())
    denied = settings['permissions']['deny']
    root = workspace.resolve().as_posix()
    for tool in ['Write', 'Edit']:
        for pattern in ['.git', '.git/**', '**/.git', '**/.git/**']:
            assert f'{tool}(/{root}/{pattern})' in denied


def test_claude_file_tools_are_confined_to_workspace_and_read_roots(tmp_path):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'source'
    (source / 'skills/example').mkdir(parents=True)
    (source / 'skills/example/SKILL.md').write_text('A skill')
    (source / 'claub.yaml').write_text(yaml.safe_dump({
        'version': 1, 'skills': ['example']
    }))
    config_path = compile_config(source, tmp_path / 'runtime')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    attachments = tmp_path / 'home' / 'attachments' / 'main'
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config_path), config_dir=config_path.parent,
        mcp_configs=[], disallowed_skills=[], read_roots=[attachments, Path('/tmp/playwright')])
    cmd = process._build_command(None)
    allowed = json.loads(cmd[cmd.index('--settings') + 1])['permissions']['allow']
    # Bare file-tool allows would grant every path in the container.
    assert not {'Read', 'Glob', 'Grep', 'Write', 'Edit'} & set(allowed)
    assert f'Read(/{attachments.as_posix()}/**)' in allowed
    assert 'Read(//tmp/playwright/**)' in allowed
    skills = (config_path.parent / 'skills/example').resolve().as_posix()
    assert f'Read(/{skills}/**)' in allowed
    assert not any(rule.startswith(('Write(', 'Edit(')) for rule in allowed)


def test_claude_rejects_glob_metacharacters_in_workspace_prefix(tmp_path):
    from claude_assistant.claub_config import compile_config
    from claude_assistant.claude_process import ConfigurationError
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'claub.yaml').write_text(yaml.safe_dump({
        'version': 1, 'files': {'deny': ['private/**']}
    }))
    config_path = compile_config(source, tmp_path / 'runtime')
    workspace = tmp_path / 'workspace[test]'
    workspace.mkdir()
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config_path), config_dir=config_path.parent,
        mcp_configs=[], disallowed_skills=[])
    with pytest.raises(ConfigurationError, match='workspace path'):
        process._build_command(None)


def test_a_process_starts_with_an_index_over_its_cap(tmp_path):
    """An over-cap notes index is cut with a marker; the start goes on."""
    config = tmp_path / 'runtime'
    config.mkdir(mode=0o700)
    (config / '.claub-generated').touch()
    (config / 'agents.yaml').write_text('{}\n')
    (config / 'settings.json').write_text(json.dumps({'permissions': {'allow': ['Read'], 'deny': []}}))
    workspace = tmp_path / 'workspace'
    (workspace / 'memory').mkdir(parents=True)
    (workspace / 'memory/index.md').write_text(''.join(f'- [note {i}](note-{i}.md)\n' for i in range(2000)))
    process = build_agent_process(name='main', workspace=workspace,
        config=load_config(config / 'agents.yaml'), config_dir=config,
        mcp_configs=[], disallowed_skills=[])
    cmd = process._build_command(None)
    prompt = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert f"## Notes index of main ({(workspace / 'memory/index.md').resolve()})" in prompt
    assert '[note 0](note-0.md)' in prompt and '[note 1999](note-1999.md)' not in prompt
    assert 'notes index of main is cut here' in prompt


# --- Generated config (home) and the user's own Claude Code config (host): the one marker decides ---

def _instance(tmp_path, runtime_keys=None, drop=(), **changes):
    """An instance compiled from claub.yaml: topics main and research, research's child Prep, a conversation in Prep.

    *drop* names top-level keys left out of claub.yaml (``model``, ``effort``).
    """
    from claude_assistant.agent_runtime import AgentRuntime
    from claude_assistant.claub_config import compile_config
    from claude_assistant.config import discover_skills
    from claude_assistant.store import Store
    from tests.fakes import make_topics

    home = tmp_path / 'instance'
    source = home / 'config'
    (source / 'skills/shared').mkdir(parents=True)
    (source / 'skills/shared/SKILL.md').write_text('---\nname: shared\ndescription: global\n---\n')
    (source / 'INSTRUCTIONS.md').write_text('INSTANCE TEXT\n')
    raw = {'version': 1, 'model': 'haiku', 'effort': 'low', 'skills': ['shared'],
           'mcp_servers': {'demo': {'transport': 'http', 'url': 'http://127.0.0.1:1/mcp'}}, **changes}
    for key in drop:
        raw.pop(key)
    if runtime_keys:
        raw['runtime'] = runtime_keys
    (source / 'claub.yaml').write_text(yaml.safe_dump(raw))
    compiled = tmp_path / 'compiled'
    compile_config(source, compiled)
    store = Store.open(home / 'data' / 'claub.sqlite3')
    layout = make_topics(store, home, ('main', 'research'))
    runtime = AgentRuntime(config=load_config(compiled / 'agents.yaml'), store=store, config_dir=compiled,
                           mcp_config=compiled / 'mcp.json', all_skills=discover_skills(compiled / 'skills'),
                           layout=layout)
    runtime.builder.mcp_port = 9400
    # As ClaubCore sets it from the instance's features.
    from claude_assistant.features import default_features, harness_of
    runtime.builder.harness = harness_of(default_features(runtime.config))
    research = store.topics.get(store.topics.id_of('research'))
    prep = store.topics.create_child(research.id, 'Prep', actor='test')
    workspace = home / 'workspace'
    (workspace / 'topics' / research.folder / 'TOPIC.md').write_text('RESEARCH RULES\n')
    conv = runtime.new_conversation('research', 'chat', topic_id=prep.id)
    folders = [workspace / 'topics' / research.folder, workspace / 'topics' / prep.folder]
    return runtime, conv, compiled, workspace, folders


HOME = {'tools': {'delegation': True, 'mcp': {'allow': {'demo': ['*'], 'memory': ['*']}}}}
HOST = {'claude_config': 'host', 'permission_mode': 'auto'}


def _shape(cmd, compiled):
    """*cmd* with what differs run to run named: the private files by their kind, the settings JSON."""
    out = []
    for index, arg in enumerate(cmd):
        if index and cmd[index - 1] == '--settings':
            arg = '<settings>'
        elif Path(arg).parent == compiled and Path(arg).is_file():
            arg = f'<{Path(arg).name.split("-")[0]}>'
        out.append(arg)
    return out


def test_generated_config_keeps_its_flags_and_accept_edits(tmp_path):
    """The whole command line of a home process, pinned: what an instance on generated config runs."""
    runtime, conv, compiled, workspace, (research, prep) = _instance(tmp_path, **HOME)
    process = runtime.builder.build_process('research', conv)
    assert process.cwd == workspace
    assert _shape(process._build_command('session-1'), compiled) == [
        'claude', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
        '--permission-mode', 'acceptEdits', '--permission-prompts', 'none',
        '--replay-user-messages', '--include-partial-messages', '--system-prompt-snapshot', 'off',
        '--add-dir', str(research), '--add-dir', str(prep),
        '--append-system-prompt-file', '<instructions>',
        '--settings', '<settings>', '--setting-sources', '',
        '--tools', 'Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,Skill,Agent,SendMessage,TaskStop',
        '--strict-mcp-config',
        '--mcp-config', '<granted>', '<mcp>',
        '--allowedTools', 'mcp__demo__*',
        '--model', 'haiku', '--effort', 'low', '--resume', 'session-1',
    ]
    process.discard_private_files()


def test_a_granted_always_load_server_puts_the_other_servers_tools_on_demand(tmp_path):
    runtime, conv, _, _, _ = _instance(tmp_path, **HOME)
    process = runtime.builder.build_process('research', conv)

    def tools():
        cmd = process._build_command(None)
        return cmd[cmd.index('--tools') + 1].split(',')

    assert 'ToolSearch' not in tools()
    process.granted_mcp['mcpServers']['demo']['alwaysLoad'] = True
    assert 'ToolSearch' in tools()
    process.discard_private_files()


def test_generated_config_is_strict_even_without_an_mcp_file(tmp_path):
    config = tmp_path / 'runtime'
    config.mkdir()
    (config / '.claub-generated').touch()
    (config / 'agents.yaml').write_text('{}\n')
    (config / 'settings.json').write_text(json.dumps({'permissions': {'allow': [], 'deny': []}}))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    process = build_agent_process(name='main', workspace=workspace, config=load_config(config / 'agents.yaml'),
                                  config_dir=config, mcp_configs=[], disallowed_skills=[])
    cmd = process._build_command(None)
    assert cmd.count('--strict-mcp-config') == 1 and '--mcp-config' not in cmd


def test_host_config_passes_no_settings_tools_or_strict_mcp(tmp_path):
    """The whole command line of a process on the user's own Claude Code config, pinned."""
    runtime, conv, compiled, workspace, (research, prep) = _instance(tmp_path, HOST)
    assert not (compiled / '.claub-generated').exists()
    process = runtime.builder.build_process('research', conv)
    cmd = process._build_command('session-1')
    for flag in ('--settings', '--setting-sources', '--tools', '--strict-mcp-config'):
        assert flag not in cmd
    assert cmd[cmd.index('--permission-mode') + 1] == 'auto'
    harness = process._private_files['mcp']
    assert str(harness) in cmd[cmd.index('--mcp-config'):] and harness.parent == compiled
    assert harness.stat().st_mode & 0o077 == 0 and 'Bearer ' in harness.read_text()
    assert _shape(cmd, compiled) == [
        'claude', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
        '--permission-mode', 'auto', '--permission-prompts', 'none',
        '--replay-user-messages', '--include-partial-messages', '--system-prompt-snapshot', 'off',
        '--add-dir', str(research), '--add-dir', str(prep),
        '--append-system-prompt-file', '<instructions>',
        '--add-dir', str((compiled / 'skills/shared').resolve()),
        # its read roots that exist (the browser's output dir may, on the machine running the tests)
        *[arg for root in process.read_roots if root.is_dir() for arg in ('--add-dir', str(root))],
        '--mcp-config', '<granted>', '<mcp>',
        '--allowedTools', 'mcp__demo__*',
        'mcp__schedules__*', 'mcp__memory__*', 'mcp__voice__*', 'mcp__topics__*', 'mcp__passwords__*', 'mcp__subagents__*',
        '--model', 'haiku', '--effort', 'low', '--resume', 'session-1',
    ]
    process.discard_private_files()


# An instance on the user's own Claude Code config, in auto mode, with the whole environment.
WORK = {'claude_config': 'host', 'permission_mode': 'auto', 'pass_env': ['*']}


def test_host_config_without_a_model_or_effort_passes_neither(tmp_path):
    """The whole command line of a work conversation, pinned: no --model or --effort unless claub.yaml or the topic
    sets one, so the user's own default model and routing apply."""
    runtime, conv, compiled, workspace, (research, prep) = _instance(tmp_path, WORK, drop=('model', 'effort'))
    process = runtime.builder.build_process('research', conv)
    assert _shape(process._build_command('session-1'), compiled) == [
        'claude', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
        '--permission-mode', 'auto', '--permission-prompts', 'none',
        '--replay-user-messages', '--include-partial-messages', '--system-prompt-snapshot', 'off',
        '--add-dir', str(research), '--add-dir', str(prep),
        '--append-system-prompt-file', '<instructions>',
        '--add-dir', str((compiled / 'skills/shared').resolve()),
        *[arg for root in process.read_roots if root.is_dir() for arg in ('--add-dir', str(root))],
        '--mcp-config', '<granted>', '<mcp>',
        '--allowedTools', 'mcp__demo__*',
        'mcp__schedules__*', 'mcp__memory__*', 'mcp__voice__*', 'mcp__topics__*', 'mcp__passwords__*', 'mcp__subagents__*',
        '--resume', 'session-1',
    ]
    process.discard_private_files()
    # A topic that sets them is the explicit choice that passes them.
    topics = runtime.store.topics
    topics.set_setting(topics.id_of('research'), 'model', 'opus', actor='test')
    topics.set_setting(topics.id_of('research'), 'effort', 'high', actor='test')
    process = runtime.builder.build_process('research', conv)
    cmd = process._build_command(None)
    assert cmd[cmd.index('--model') + 1] == 'opus' and cmd[cmd.index('--effort') + 1] == 'high'
    process.discard_private_files()


def test_without_schedules_a_process_gets_no_schedules_or_reach_server(tmp_path):
    app = {'enabled': True, 'url': 'http://localhost:9420'}
    for schedules, servers in ((True, ['schedules', 'memory', 'voice', 'topics', 'reach', 'pages', 'passwords', 'subagents']),
                               (False, ['memory', 'voice', 'topics', 'pages', 'passwords', 'subagents'])):
        runtime, conv, _, _, _ = _instance(tmp_path / str(schedules), WORK, drop=('model', 'effort'), app=app,
                                           schedules={'enabled': schedules})
        process = runtime.builder.build_process('research', conv)
        assert list(process.harness_mcp['mcpServers']) == servers
        cmd = process._build_command(None)
        allowed = cmd[cmd.index('--allowedTools') + 1:]
        assert [rule for rule in allowed if rule.startswith('mcp__') and rule != 'mcp__demo__*'] == [
            f'mcp__{name}__*' for name in servers]
        process.discard_private_files()


def test_a_voice_copy_on_host_config_gets_medium_effort_too(tmp_path):
    """No model set anywhere: the user's default model, but the call still answers fast."""
    runtime, conv, compiled, _, _ = _instance(tmp_path, WORK, drop=('model', 'effort'))
    process = runtime.builder.build_voice_process('research', conv)
    cmd = process._build_command(None)
    assert '--model' not in cmd and cmd[cmd.index('--effort') + 1] == 'medium' and '--no-session-persistence' in cmd
    process.discard_private_files()


def test_a_voice_copy_runs_on_the_conversations_own_voice_model(tmp_path):
    """Ahead of the topic's voice.model and voice_models.claude, on home and host config alike; the chat process
    keeps its own model."""
    for name, (keys, extra) in {'home': (None, HOME), 'host': (WORK, {})}.items():
        runtime, conv, _, _, _ = _instance(tmp_path / name, keys, **extra)
        topics = runtime.store.topics
        topics.set_setting(topics.id_of('research'), 'voice', {'model': 'opus'}, actor='test')
        topics.set_setting(topics.id_of('research'), 'model', 'haiku', actor='test')
        runtime.models.set_conversation_voice_model(conv, 'claude-sonnet-5')
        for process, model in ((runtime.builder.build_voice_process('research', conv), 'claude-sonnet-5'),
                               (runtime.builder.build_process('research', conv), 'haiku')):
            cmd = process._build_command(None)
            assert cmd[cmd.index('--model') + 1] == model, name
            process.discard_private_files()
        runtime.models.set_conversation_voice_model(conv, None)
        process = runtime.builder.build_voice_process('research', conv)
        cmd = process._build_command(None)
        assert cmd[cmd.index('--model') + 1] == 'opus', f'{name}: cleared, the topic voice.model applies'
        process.discard_private_files()


def test_a_voice_copy_runs_on_its_topics_voice_effort_unless_the_conversation_names_one(tmp_path):
    """2.39: the topic's (inherited) ``voice.effort`` replaces medium; the conversation's own beats it; the chat
    process keeps its own effort."""
    runtime, conv, _, _, _ = _instance(tmp_path, **HOME)
    topics = runtime.store.topics
    topics.set_setting(topics.id_of('research'), 'voice', {'effort': 'xhigh'}, actor='test')

    def effort(process):
        cmd = process._build_command(None)
        process.discard_private_files()
        return cmd[cmd.index('--effort') + 1]

    assert effort(runtime.builder.build_voice_process('research', conv)) == 'xhigh'
    assert effort(runtime.builder.build_process('research', conv)) == 'low'
    runtime.models.set_conversation_voice_effort(conv, 'high')
    assert effort(runtime.builder.build_voice_process('research', conv)) == 'high'


def test_a_voice_copy_on_generated_config_keeps_medium_effort(tmp_path):
    runtime, conv, compiled, _, _ = _instance(tmp_path, **HOME)
    process = runtime.builder.build_voice_process('research', conv)
    cmd = process._build_command(None)
    assert cmd[cmd.index('--effort') + 1] == 'medium' and cmd[cmd.index('--model') + 1] == 'haiku'
    process.discard_private_files()


# What a plain `claude` on a work box may depend on, and what Claub must never touch there.
USER_ENV = {'ANTHROPIC_BASE_URL': 'https://gateway.example', 'ANTHROPIC_MODEL': 'their-default',
            'CLAUDE_CODE_USE_BEDROCK': '1', 'DISABLE_TELEMETRY': '1', 'HTTPS_PROXY': 'http://proxy:3128',
            'GIT_EDITOR': 'vim', 'TMPDIR': '/var/tmp/someone', 'HOME': '/home/someone', 'PATH': '/opt/x/bin:/usr/bin'}
CLAUB_ADDS = {'CLAUB_SECRET_URL', 'CLAUB_SECRET_TOKEN', 'CLAUB_AGENT_NAME', 'CLAUB_BROWSER_PROFILE', 'CLAUB_CONVERSATION_ID', 'CLAUB_TOPIC_ID',
              'CLAUB_WORKSPACE', 'CLAUB_TOPIC_DIR', 'CLAUB_TOP_DIR'}


def _user_env(monkeypatch):
    for key, value in USER_ENV.items():
        monkeypatch.setenv(key, value)
    for key in ('MCP_TOOL_TIMEOUT', 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS', 'CLAUDE_AUTOCOMPACT_PCT_OVERRIDE'):
        monkeypatch.delenv(key, raising=False)


def test_host_config_env_is_the_servers_with_only_claubs_own_added(tmp_path, monkeypatch):
    """The whole environment of a work conversation, pinned: the server's, every value as it was, plus Claub's
    CLAUB_* names. Background tasks stay on (Claub reads them since 2026-11-28)."""
    import os
    _user_env(monkeypatch)
    runtime, conv, _, _, _ = _instance(tmp_path, WORK, drop=('model', 'effort'))
    process = runtime.builder.build_process('research', conv)
    for env in (process._env(), runtime.builder.build_voice_process('research', conv)._env()):
        assert {key: env[key] for key in os.environ} == dict(os.environ)
        assert set(env) - set(os.environ) == CLAUB_ADDS


def test_generated_config_env_keeps_its_allowlist_and_additions(tmp_path, monkeypatch):
    """The home environment, pinned: the allowlist, Claub's names, its editor, MCP timeout and compaction point."""
    _user_env(monkeypatch)
    runtime, conv, _, _, _ = _instance(tmp_path, compact_pct=50, **HOME)
    env = runtime.builder.build_process('research', conv)._env()
    assert 'ANTHROPIC_BASE_URL' not in env and 'CLAUDE_CODE_USE_BEDROCK' not in env
    assert {key: env[key] for key in ('HOME', 'PATH', 'TMPDIR', 'HTTPS_PROXY')} == {
        key: USER_ENV[key] for key in ('HOME', 'PATH', 'TMPDIR', 'HTTPS_PROXY')}
    assert CLAUB_ADDS <= set(env)
    assert (env['GIT_EDITOR'], env['MCP_TOOL_TIMEOUT'], env['CLAUDE_AUTOCOMPACT_PCT_OVERRIDE']) == (
        'true', '90000000', '50')
    assert 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS' not in env


def test_host_config_builds_the_prompt_with_instance_instructions_and_skills(tmp_path):
    runtime, conv, compiled, workspace, (research, prep) = _instance(tmp_path, HOST)
    process = runtime.builder.build_process('research', conv)
    cmd = process._build_command(None)
    prompt = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert prompt.startswith('You are a persistent Claub assistant.')
    assert 'INSTANCE TEXT' in prompt and 'RESEARCH RULES' in prompt and '## Topic: Prep' in prompt
    skill = (compiled / 'skills/shared').resolve()
    assert f'- shared: global ({skill / "SKILL.md"})' in prompt
    added = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--add-dir']
    assert str(skill) in added
    # The user's own tools apply: the prompt says nothing about tool limits.
    assert 'Shell execution' not in prompt and 'unavailable' not in prompt
    process.discard_private_files()


def test_host_config_adds_its_existing_read_roots(tmp_path):
    """On the user's config no generated settings carry the read roots, so each that exists is an --add-dir. The
    attachments folder is made with the process, so one sent while it runs is readable without a restart."""
    runtime, conv, _, _, _ = _instance(tmp_path, HOST)
    attachments = runtime.layout.attachments_dir / 'research'
    process = runtime.builder.build_process('research', conv)
    cmd = process._build_command(None)
    assert attachments.is_dir() and str(attachments) in [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--add-dir']
    process.read_roots.append(tmp_path / 'not-there')
    cmd = process._build_command(None)
    assert str(tmp_path / 'not-there') not in cmd


def test_a_narrowed_harness_server_keeps_only_its_grant_in_host_mode(tmp_path):
    runtime, conv, compiled, _, _ = _instance(tmp_path, HOST)
    topics = runtime.store.topics
    topics.set_setting(topics.id_of('research'), 'grants', {'demo': ['*'], 'memory': ['search']}, actor='test')
    cmd = runtime.builder.build_process('research', conv)._build_command(None)
    allowed = cmd[cmd.index('--allowedTools') + 1:cmd.index('--model')]
    assert 'mcp__memory__search' in allowed and 'mcp__memory__*' not in allowed and 'mcp__topics__*' in allowed


def test_chain_topic_folders_are_added_dirs(tmp_path):
    for mode, (keys, changes) in {'home': (None, HOME), 'host': (HOST, {})}.items():
        runtime, conv, compiled, workspace, folders = _instance(tmp_path / mode, keys, **changes)
        process = runtime.builder.build_process('research', conv)
        # From the top-level topic down; the root has no folder.
        assert process.add_dirs == folders
        cmd = process._build_command(None)
        added = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--add-dir']
        assert added[:2] == [str(folder) for folder in folders]
        top = runtime.builder.build_process('main', runtime.new_conversation('main', 'chat'))
        assert [folder.name for folder in top.add_dirs] == ['main-000000']


def test_the_prompt_names_the_working_directory_and_the_workspace(tmp_path):
    from claude_assistant.claude_process import AgentProcess, base_instructions
    workspace, repo = tmp_path / 'workspace', tmp_path / 'repo'
    at_home = base_instructions(workspace, workspace, tools='Shell execution and native delegation are unavailable. ')
    # At home the text is what it always was.
    assert at_home.startswith(
        'You are a persistent Claub assistant. Use the provided file tools for workspace files and configured '
        'MCP tools for other tasks. Shell execution and native delegation are unavailable. Respond with a final '
        f'answer.\n\nYour working directory is {workspace}, the one workspace of this instance: every topic has a '
        'folder under topics/ there. The machines\' topic folders, under '
        f'{tmp_path / "machines"}, are read-only to you. Every conversation belongs to a topic;')
    away = base_instructions(workspace, repo, tools=None)
    assert f'Your working directory is {repo}.' in away
    assert f"This instance's workspace is {workspace}" in away and 'folder under topics/ there' in away
    assert 'Shell execution' not in away and f'working directory is {workspace}' not in away
    assert away.split('Every conversation belongs to a topic;')[1] == at_home.split('Every conversation belongs to a topic;')[1]
    # A process started elsewhere says so in its prompt, and its topic's folder stays under the workspace.
    workspace.mkdir()
    repo.mkdir()
    process = AgentProcess(workspace=workspace, cwd=repo, agent_name='main')
    assert process.cwd == repo and AgentProcess(workspace=workspace).cwd == workspace
    cmd = process._build_command(None)
    prompt = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert f'Your working directory is {repo}.' in prompt and f'Folder: {workspace.resolve()}.' in prompt
    process.discard_private_files()


def test_subagents_load_in_host_mode(tmp_path):
    runtime, conv, compiled, workspace, (research, prep) = _instance(tmp_path, HOST)
    (research / 'subagents').mkdir()
    (research / 'subagents/intel.md').write_text('---\nname: intel\ndescription: Research\n---\nResearch hard.')
    (prep / 'skills/method').mkdir(parents=True)
    (prep / 'skills/method/SKILL.md').write_text('---\nname: method\n---\n')
    process = runtime.builder.build_process('research', conv)
    cmd = process._build_command(None)
    assert '--agents' not in cmd
    prompt = Path(cmd[cmd.index('--append-system-prompt-file') + 1]).read_text()
    assert '## Subagents' in prompt and '- intel: Research' in prompt
    assert f"- method: (no description) ({prep / 'skills/method/SKILL.md'})" in prompt
    process.discard_private_files()


@pytest.mark.asyncio
async def test_a_process_starts_in_its_directory(tmp_path, monkeypatch):
    import asyncio
    from claude_assistant.claude_process import AgentProcess
    workspace, repo = tmp_path / 'workspace', tmp_path / 'repo'
    workspace.mkdir()
    repo.mkdir()
    seen = {}
    real = asyncio.create_subprocess_exec

    async def spawn(*cmd, **kwargs):
        seen.update(kwargs)
        return await real('true', stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                          stderr=asyncio.subprocess.PIPE)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    process = AgentProcess(workspace=workspace, cwd=repo, agent_name='main')
    await process.start()
    assert seen['cwd'] == repo
    await process.stop()
