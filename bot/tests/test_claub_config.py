import json
import re
from pathlib import Path

import pytest
import yaml

from claude_assistant.config import load_config, resolve_voice_model, resolve_voice_name
from tests.fakes import make_topics


def compile_source(tmp_path, changes=None):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'config'
    source.mkdir(exist_ok=True)
    raw = {'version': 1}
    raw.update(changes or {})
    (source / 'claub.yaml').write_text(yaml.safe_dump(raw))
    return compile_config(source, tmp_path / 'generated')


def test_compile_loads_runtime_without_modifying_source(tmp_path):
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'INSTRUCTIONS.md').write_text('Global instructions\n')
    (source / 'skills/example').mkdir(parents=True)
    (source / 'skills/example/SKILL.md').write_text('A skill')
    output = compile_source(tmp_path, {'skills': ['example'], 'hooks': {'start': ['echo hello']}})
    assert load_config(output).on_start == ['echo hello']
    assert load_config(output).allowed_skills == ['example']
    assert (output.parent / 'CLAUDE.md').read_text() == 'Global instructions\n'
    assert (output.parent / 'skills/example/SKILL.md').read_text() == 'A skill'
    assert (output.parent / '.claub-generated').exists()
    assert not (source / 'agents.yaml').exists()
    assert (source / 'INSTRUCTIONS.md').read_text() == 'Global instructions\n'


def test_compiled_voice_name_and_model_are_the_instance_default_a_topic_overrides(tmp_path, store):
    output = compile_source(tmp_path, {
        'voice_name': 'af_heart', 'model': 'claude-opus-5-5', 'voice_models': {'claude': 'claude-sonnet-5'},
    })
    config = load_config(output)
    make_topics(store, tmp_path, ('main', 'coach'))
    store.topics.set_setting(store.topics.id_of('coach'), 'voice',
                             {'name': 'am_onyx', 'model': 'claude-haiku-4-5'}, actor='test')
    main, coach = (store.topics.resolve(store.topics.id_of(name)) for name in ('main', 'coach'))
    assert resolve_voice_name(config, coach, 'bm_george') == 'am_onyx'
    assert resolve_voice_name(config, main, 'bm_george') == 'af_heart'
    assert resolve_voice_name(config, None, 'bm_george') == 'af_heart'
    assert resolve_voice_model(config, main) == 'claude-sonnet-5'
    assert resolve_voice_model(config, coach) == 'claude-haiku-4-5'
    fallback = tmp_path / 'fallback'
    fallback.mkdir()
    assert resolve_voice_name(load_config(compile_source(fallback)), None, 'bm_george') == 'bm_george'


def test_permissions_preserve_global_denies(tmp_path):
    output = compile_source(tmp_path, {
        'tools': {'mcp': {'allow': {'demo': ['*']}, 'deny': {'demo': ['delete']}}},
        'files': {'write': False, 'deny': ['private/**']},
        'mcp_servers': {'demo': {'transport': 'stdio', 'command': 'demo', 'env': {'TOKEN': '${TOKEN}'}}},
    })
    generated = output.parent
    assert not (generated / 'agents').exists()
    permissions = json.loads((generated / 'settings.json').read_text())['permissions']
    assert {'Write', 'Edit'} <= set(permissions['deny'])
    assert {f'{tool}(/private/**)' for tool in ['Read', 'Write', 'Edit', 'Glob', 'Grep']} <= set(permissions['deny'])
    assert 'Read' in permissions['allow']
    assert 'mcp__demo__*' in permissions['allow'] and 'mcp__demo__delete' in permissions['deny']
    assert '${TOKEN}' in (generated / 'mcp.json').read_text()


@pytest.mark.parametrize('changes,field', [
    ({'agents': {'main': {'channel_id': '123'}}}, 'config.agents: unknown field'),
    ({'tool_progress': True}, 'tool_progress: unknown field'),
    ({'hooks': {'can_stop': ['true']}}, 'hooks.can_stop: unknown field'),
    ({'backend': 'claude'}, 'backend: unknown field'),
    ({'version': True}, 'version'), ({'version': 2}, 'version'), ({'surprise': 1}, 'surprise'),
    ({'skills': 'example'}, 'skills'), ({'compact_pct': True}, 'compact_pct'),
    ({'voice_name': ''}, 'voice_name'),
    ({'allowed_user_ids': [True]}, 'allowed_user_ids'), ({'heartbeat': {'extra': True}}, 'heartbeat'),
    ({'hooks': {'start': 'command'}}, 'hooks.start'), ({'hooks': {'extra': []}}, 'hooks.extra'),
    ({'tools': {'web_search': 'yes'}}, 'tools.web_search'), ({'tools': {'shell': True}}, 'tools.shell'),
    ({'tools': {'mcp': {'allow': {'demo': ['foo*']}}}}, 'tools.mcp.allow.demo'),
    ({'files': {'read': False}}, 'files'), ({'files': {'deny': ['/etc/**']}}, 'files.deny'),
    ({'files': {'deny': ['../secret']}}, 'files.deny'), ({'files': {'deny': ['a[bc]']}}, 'files.deny'),
    ({'tools': {'delegation': 'yes'}}, 'tools.delegation'),
    ({'mcp_servers': {'demo': {'transport': 'stdio', 'command': 'demo', 'args': 'x'}}}, 'args'),
    ({'mcp_servers': {'demo': {'transport': 'http', 'url': 'https://example.test', 'command': 'x'}}}, 'command'),
    ({'mcp_servers': {'demo': {'transport': 'stdio', 'command': 'demo', 'tool_timeout_sec': True}}}, 'tool_timeout_sec'),
    ({'instructions': '../outside.md'}, 'instructions'),
])
def test_rejects_invalid_fields(tmp_path, changes, field):
    with pytest.raises(ValueError, match=field):
        compile_source(tmp_path, changes)


def test_rejects_duplicate_yaml_keys(tmp_path):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'claub.yaml').write_text('version: 1\nversion: 1\nagents: {}\n')
    with pytest.raises(ValueError, match='duplicate.*version'):
        compile_config(source, tmp_path / 'out')


@pytest.mark.parametrize('relative', ['INSTRUCTIONS.md', 'skills/escape'])
def test_rejects_external_symlinks(tmp_path, relative):
    source = tmp_path / 'config'
    (source / 'skills').mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.write_text('private')
    (source / relative).symlink_to(outside)
    with pytest.raises(ValueError, match='inside|outside'):
        compile_source(tmp_path)


@pytest.mark.parametrize('changes,field', [
    ({'effort': 'extreme'}, 'effort'),
    ({'heartbeat': {'median_minutes': True}}, 'heartbeat.median_minutes'),
    ({'instructions': 'missing.md'}, 'instructions'),
])
def test_legacy_invariants_and_missing_instruction_files(tmp_path, changes, field):
    with pytest.raises(ValueError, match=field):
        compile_source(tmp_path, changes)


def test_output_must_not_overlap_source(tmp_path):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'config'
    source.mkdir()
    with pytest.raises(ValueError, match='separate'):
        compile_config(source, source / 'generated')
    with pytest.raises(ValueError, match='separate'):
        compile_config(source, tmp_path)


def test_custom_instructions_and_existing_empty_output(tmp_path):
    from claude_assistant.claub_config import compile_config
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'custom.md').write_text('Custom instructions')
    (source / 'claub.yaml').write_text(yaml.safe_dump({'version': 1, 'instructions': 'custom.md'}))
    output = tmp_path / 'output'
    output.mkdir()
    compile_config(source, output)
    assert (output / 'CLAUDE.md').read_text() == 'Custom instructions'


@pytest.mark.parametrize('changes', [
    {'mcp_servers': {'foo__bar': {'transport': 'stdio', 'command': 'example'}}},
    {'tools': {'mcp': {'allow': {'foo__bar': ['tool']}}}},
])
def test_rejects_ambiguous_mcp_server_names(tmp_path, changes):
    with pytest.raises(ValueError, match='server'):
        compile_source(tmp_path, changes)


def test_rejects_skills_root_symlink_even_inside_source(tmp_path):
    source = tmp_path / 'config'
    (source / 'actual').mkdir(parents=True)
    (source / 'skills').symlink_to(source / 'actual', target_is_directory=True)
    with pytest.raises(ValueError, match='symlink'):
        compile_source(tmp_path)


def test_generated_assets_are_private(tmp_path):
    output = compile_source(tmp_path)
    assert output.parent.stat().st_mode & 0o777 == 0o700
    for file in output.parent.rglob('*'):
        if file.is_file():
            assert file.stat().st_mode & 0o777 == 0o600


def test_file_denies_are_workspace_anchored(tmp_path):
    output = compile_source(tmp_path, {'files': {'deny': ['./private/**']}})
    permissions = json.loads((output.parent / 'settings.json').read_text())['permissions']
    assert 'Read(/private/**)' in permissions['deny']


@pytest.mark.parametrize('option,value', [('cwd', '/tmp'), ('startup_timeout_sec', 10), ('tool_timeout_sec', 30)])
def test_rejects_codex_only_mcp_options(tmp_path, option, value):
    server = {'demo': {'transport': 'stdio', 'command': 'demo', option: value}}
    with pytest.raises(ValueError, match=rf'mcp_servers.demo.{option}: unknown field'):
        compile_source(tmp_path, {'mcp_servers': server})


def test_file_deny_rejects_interior_tilde(tmp_path):
    with pytest.raises(ValueError, match='files.deny'):
        compile_source(tmp_path, {'files': {'deny': ['backup/file~']}})


def test_workspace_policy_sidecar_contains_normalized_denies(tmp_path):
    output = compile_source(tmp_path, {'files': {'deny': ['./private/**', 'secrets.txt']}})
    assert json.loads((output.parent / 'workspace-policy.json').read_text()) == {
        'deny': ['private/**', 'secrets.txt'],
    }


def test_workspace_policy_sidecar_defaults_to_empty_denies(tmp_path):
    output = compile_source(tmp_path)
    assert json.loads((output.parent / 'workspace-policy.json').read_text()) == {'deny': []}


def test_claude_preserves_scoped_tool_hook_and_attachment_access(tmp_path):
    output = compile_source(tmp_path, {
        'files': {'additional_directories': ['/tmp']},
        'hooks': {'pre_tool_use': [{
            'tools': ['mcp__playwright__browser_navigate', 'mcp__playwright__browser_file_upload'],
            'command': '/app/hooks/example-guard.py',
        }]},
    })
    settings = json.loads((output.parent / 'settings.json').read_text())
    assert settings['permissions']['additionalDirectories'] == ['/tmp']
    hook = settings['hooks']['PreToolUse'][0]
    assert re.fullmatch(hook['matcher'], 'mcp__playwright__browser_navigate')
    assert re.fullmatch(hook['matcher'], 'mcp__playwright__browser_file_upload')
    assert not re.fullmatch(hook['matcher'], 'mcp__playwright__browser_navigate_extra')
    assert hook['hooks'] == [{'type': 'command', 'command': '/app/hooks/example-guard.py'}]


def test_pre_tool_hook_accepts_exact_builtin_tool_names(tmp_path):
    output = compile_source(tmp_path, {'hooks': {'pre_tool_use': [{
        'tools': ['WebFetch', 'mcp__playwright__browser_navigate'],
        'command': '/hook',
    }]}})
    hook = json.loads((output.parent / 'settings.json').read_text())['hooks']['PreToolUse'][0]
    assert re.fullmatch(hook['matcher'], 'WebFetch')
    assert re.fullmatch(hook['matcher'], 'mcp__playwright__browser_navigate')
    assert not re.fullmatch(hook['matcher'], 'WebFetchExtra')
    assert not re.fullmatch(hook['matcher'], 'WebSearch')


@pytest.mark.parametrize('name', ['Web*', 'webfetch', 'Web Fetch', 'Bash(rm:*)', '.*', 'mcp__demo'])
def test_pre_tool_hook_rejects_patterns_and_malformed_names(tmp_path, name):
    with pytest.raises(ValueError, match='tools'):
        compile_source(tmp_path, {'hooks': {'pre_tool_use': [{'tools': [name], 'command': '/hook'}]}})


@pytest.mark.parametrize('changes,field', [
    ({'hooks': {'pre_tool_use': [{'tools': ['mcp__demo__*'], 'command': '/hook'}]}}, 'tools'),
    ({'files': {'additional_directories': ['../tmp']}}, 'additional_directories'),
])
def test_rejects_unportable_tool_hooks_and_directories(tmp_path, changes, field):
    with pytest.raises(ValueError, match=field):
        compile_source(tmp_path, changes)


def test_quiet_hours_default_to_two_to_six_local_and_take_a_zone(tmp_path):
    from claude_assistant.quiet_hours import QuietHours
    (tmp_path / 'default').mkdir()
    assert load_config(compile_source(tmp_path / 'default')).quiet_hours == QuietHours()
    output = compile_source(tmp_path, {'quiet_hours': {'timezone': 'America/New_York'}})
    assert load_config(output).quiet_hours == QuietHours(start=2, end=6, timezone='America/New_York')


@pytest.mark.parametrize('quiet_hours,message', [
    ({'timezone': 'Eastern'}, 'IANA time zone'),
    ({'timezone': '../../etc/passwd'}, 'IANA time zone'),
    ({'start': 24}, 'hour from 0 to 23'),
    ({'end': True}, 'hour from 0 to 23'),
    ({'start': 6}, 'must differ'),
    ({'zone': 'UTC'}, 'zone: unknown field'),
    ('America/New_York', 'quiet_hours: must be a mapping'),
])
def test_rejects_malformed_quiet_hours(tmp_path, quiet_hours, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        compile_source(tmp_path, {'quiet_hours': quiet_hours})


def write_base(tmp_path, base, relative='shared/base.yaml'):
    path = tmp_path / 'config' / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(base if isinstance(base, str) else yaml.safe_dump(base))


def test_base_layers_shared_settings_under_the_instance(tmp_path):
    write_base(tmp_path, {
        'model': 'sonnet',
        'tools': {'web_search': True, 'mcp': {'allow': {'sandbox': ['*'], 'playwright': ['*']},
                                              'deny': {'playwright': ['browser_drop']}}},
        'hooks': {'pre_tool_use': [{'tools': ['WebFetch'], 'command': '/app/hooks/webfetch.py'}],
                  'start': ['echo shared']},
        'mcp_servers': {'sandbox': {'transport': 'stdio', 'command': 'sandbox'}},
    })
    output = compile_source(tmp_path, {
        'base': 'shared/base.yaml', 'model': 'opus',
        'tools': {'mcp': {'allow': {'playwright': ['*'], 'git': ['*']}}},
        'hooks': {'pre_tool_use': [{'tools': ['mcp__playwright__browser_type'], 'command': '/claub/config/hooks/gate.py'}],
                  'start': ['echo shared', 'echo instance']},
        'mcp_servers': {'git': {'transport': 'stdio', 'command': 'git-mcp'}},
    })
    config = load_config(output)
    assert config.model == 'opus'
    assert config.on_start == ['echo shared', 'echo instance']
    settings = json.loads((output.parent / 'settings.json').read_text())
    assert {'WebSearch', 'mcp__sandbox__*', 'mcp__playwright__*', 'mcp__git__*'} <= set(settings['permissions']['allow'])
    assert settings['permissions']['allow'].count('mcp__playwright__*') == 1
    assert 'mcp__playwright__browser_drop' in settings['permissions']['deny']
    commands = [hook['hooks'][0]['command'] for hook in settings['hooks']['PreToolUse']]
    assert commands == ['/app/hooks/webfetch.py', '/claub/config/hooks/gate.py']
    assert set(json.loads((output.parent / 'mcp.json').read_text())['mcpServers']) == {'sandbox', 'git'}


EXAMPLE_BASE = Path(__file__).resolve().parents[2] / 'example-claub' / 'shared' / 'base.yaml'


def test_example_shared_base_wires_the_browser_and_sandbox_from_the_environment(tmp_path):
    """The documented base compiles; its ${...} references reach the compiled
    MCP config unexpanded (Claub fills them in per process, grants.py)."""
    write_base(tmp_path, EXAMPLE_BASE.read_text())
    output = compile_source(tmp_path, {'base': 'shared/base.yaml'})
    config = load_config(output)
    # The bridge closes idle browsers and leases them per conversation: no lifecycle hooks.
    assert config.on_start == [] and config.on_stop == []
    servers = json.loads((output.parent / 'mcp.json').read_text())['mcpServers']
    assert servers['playwright'] == {
        'type': 'stdio', 'command': 'uv', 'args': ['--directory', '/app/mcps/browser', 'run', 'server.py'],
        'env': {'CLAUB_AGENT_NAME': '${CLAUB_AGENT_NAME}',
                'CLAUB_BROWSER_PROFILE': '${CLAUB_BROWSER_PROFILE}',
                'CLAUB_CONVERSATION_ID': '${CLAUB_CONVERSATION_ID}',
                'CLAUB_BROWSER_BRIDGE_URL': '${CLAUB_BROWSER_BRIDGE_URL}',
                'BROWSER_BRIDGE_SECRET': '${BROWSER_BRIDGE_SECRET}',
                'CLAUB_SECRET_URL': '${CLAUB_SECRET_URL:-}',
                'CLAUB_SECRET_TOKEN': '${CLAUB_SECRET_TOKEN:-}'}}
    assert servers['sandbox']['env'] == {'CLAUB_AGENT_NAME': '${CLAUB_AGENT_NAME}',
                                         'EXEC_BRIDGE_SECRET': '${EXEC_BRIDGE_SECRET}',
                                         'EXEC_BRIDGE_URL': '${EXEC_BRIDGE_URL}'}


def test_harness_mcp_names_in_mcp_servers_are_refused(tmp_path):
    for name in ('schedules', 'memory', 'voice', 'reach', 'topics'):
        with pytest.raises(ValueError, match=f'mcp_servers.{name}.*built in.*delete it'):
            compile_source(tmp_path, {'mcp_servers': {name: {'transport': 'http', 'url': 'http://127.0.0.1:9400/mcp'}}})
    servers = {'other': {'transport': 'http', 'url': 'http://127.0.0.1:1/mcp'}}
    output = compile_source(tmp_path, {'mcp_servers': servers})
    assert set(json.loads((output.parent / 'mcp.json').read_text())['mcpServers']) == {'other'}


def test_runtime_max_processes(tmp_path):
    for name in 'abc':
        (tmp_path / name).mkdir()
    assert load_config(compile_source(tmp_path / 'a', {})).max_processes == 4
    assert load_config(compile_source(tmp_path / 'b', {'runtime': {'max_processes': 6}})).max_processes == 6
    with pytest.raises(ValueError, match='runtime.max_processes'):
        compile_source(tmp_path / 'c', {'runtime': {'max_processes': 0}})


@pytest.mark.parametrize('base,changes,field', [
    ({'version': 1}, {}, 'base.version'),
    ({'agents': {'main': {'channel_id': '9'}}}, {}, 'base.agents'),
    ({'base': 'other.yaml'}, {}, 'base.base'),
    ({'app': {'enabled': True}}, {}, 'base.app: belongs in claub.yaml'),
    ({'embeds': {}}, {}, 'base.embeds: belongs in claub.yaml'),
    ({'surprise': 1}, {}, 'base.surprise'),
    ({'tools': {'web_search': True}}, {'tools': ['web_search']}, 'tools'),
    ('model: a\nmodel: b\n', {}, 'duplicate'),
    ('[]', {}, 'base: must be a mapping'),
])
def test_base_rejects_misplaced_or_conflicting_fields(tmp_path, base, changes, field):
    write_base(tmp_path, base)
    with pytest.raises(ValueError, match=field):
        compile_source(tmp_path, {'base': 'shared/base.yaml', **changes})


@pytest.mark.parametrize('relative,message', [
    ('../base.yaml', 'base: path must remain inside config'),
    ('/etc/base.yaml', 'base: path must remain inside config'),
    ('missing.yaml', 'base: file does not exist'),
])
def test_base_must_be_an_existing_file_inside_config(tmp_path, relative, message):
    (tmp_path / 'base.yaml').write_text('model: sonnet\n')
    with pytest.raises(ValueError, match=message):
        compile_source(tmp_path, {'base': relative})


def test_app_section_parses_and_defaults_off(tmp_path):
    default = tmp_path / 'default'
    default.mkdir()
    assert load_config(compile_source(default)).app_enabled is False
    on = load_config(compile_source(tmp_path, {'app': {'enabled': True, 'url': 'https://Claub.example.com/'}}))
    assert on.app_enabled is True and on.app_url == 'https://claub.example.com'
    for given, origin in [('https://claub.example.com:443/', 'https://claub.example.com'),
                          ('http://Claub.example.com:80', 'http://claub.example.com'),
                          ('http://127.0.0.1:9433', 'http://127.0.0.1:9433')]:
        out = tmp_path / ('o' + str(abs(hash(given))))
        out.mkdir()
        assert load_config(compile_source(out, {'app': {'enabled': True, 'url': given}})).app_url == origin
    for changes, field in [({'app': {'enabled': 'yes'}}, 'app.enabled'), ({'app': {'port': 9420}}, 'app.port'),
                           ({'app': True}, 'app'), ({'app': {'enabled': True}}, 'app.url: required'),
                           ({'app': {'enabled': True, 'url': 'https://claub.example.com/app'}}, 'app.url'),
                           ({'app': {'enabled': True, 'url': 'claub.example.com'}}, 'app.url'),
                           ({'app': {'enabled': True, 'url': 'https://u:p@claub.example.com'}}, 'app.url'),
                           ({'app': {'enabled': True, 'url': 'https://claub.example.com:x'}}, 'app.url')]:
        bad = tmp_path / field.replace('.', '-')
        bad.mkdir(exist_ok=True)
        with pytest.raises(ValueError, match=field):
            compile_source(bad, changes)


def _compiled(tmp_path, name, changes=None):
    (tmp_path / name).mkdir()
    return compile_source(tmp_path / name, changes)


def test_claude_config_defaults_to_generated_and_refuses_other_values(tmp_path):
    assert (_compiled(tmp_path, 'a').parent / '.claub-generated').is_file()
    assert (_compiled(tmp_path, 'b', {'runtime': {'claude_config': 'generated'}}).parent / '.claub-generated').is_file()
    with pytest.raises(ValueError, match='runtime.claude_config'):
        _compiled(tmp_path, 'c', {'runtime': {'claude_config': 'user'}})


def test_host_config_writes_no_marker_but_keeps_the_other_assets(tmp_path):
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'INSTRUCTIONS.md').write_text('Instance instructions\n')
    (source / 'skills/example').mkdir(parents=True)
    (source / 'skills/example/SKILL.md').write_text('A skill')
    servers = {'demo': {'transport': 'http', 'url': 'http://127.0.0.1:1/mcp'}}
    generated = compile_source(tmp_path, {'runtime': {'claude_config': 'host'}, 'mcp_servers': servers}).parent
    assert not (generated / '.claub-generated').exists()
    assert (generated / 'CLAUDE.md').read_text() == 'Instance instructions\n'
    assert (generated / 'skills/example/SKILL.md').read_text() == 'A skill'
    assert set(json.loads((generated / 'mcp.json').read_text())['mcpServers']) == {'demo'}
    assert 'permissions' in json.loads((generated / 'settings.json').read_text())
    assert json.loads((generated / 'workspace-policy.json').read_text()) == {'deny': []}
    # The mode is the marker alone: the compiled config does not carry it.
    assert 'claude_config' not in yaml.safe_load((generated / 'agents.yaml').read_text())


@pytest.mark.parametrize('changes,named', [
    ({'tools': {'web_search': True}}, 'tools'),
    ({'files': {'deny': ['private/**']}}, 'files'),
    ({'hooks': {'pre_tool_use': [{'tools': ['WebFetch'], 'command': 'true'}]}}, 'hooks.pre_tool_use'),
    ({'tools': {}, 'files': {}}, 'tools, files'),
])
def test_host_config_refuses_tools_files_and_tool_hooks(tmp_path, changes, named):
    message = f'runtime.claude_config: host: {re.escape(named)} appl(y|ies) only to generated config; set them in your Claude Code settings'
    with pytest.raises(ValueError, match=message):
        compile_source(tmp_path, {'runtime': {'claude_config': 'host'}, **changes})


def test_host_config_keeps_the_start_and_stop_hooks(tmp_path):
    output = compile_source(tmp_path, {'runtime': {'claude_config': 'host'}, 'hooks': {'start': ['echo hi']}})
    assert load_config(output).on_start == ['echo hi']


def test_runtime_permission_mode(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).permission_mode == 'acceptEdits'
    for mode in ('acceptEdits', 'auto', 'dontAsk'):
        output = _compiled(tmp_path, mode, {'runtime': {'permission_mode': mode}})
        assert load_config(output).permission_mode == mode
    for bad in ('bypassPermissions', 'manual', 'plan', '', True):
        with pytest.raises(ValueError, match='runtime.permission_mode'):
            _compiled(tmp_path, f'bad-{bad}', {'runtime': {'permission_mode': bad}})


def test_runtime_default_dir(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).default_dir is None
    output = _compiled(tmp_path, 'b', {'runtime': {'default_dir': '/home/me/repo'}})
    assert load_config(output).default_dir == '/home/me/repo'
    for index, bad in enumerate(('repo', '~/repo', '/home/me/../you', '', 7)):
        with pytest.raises(ValueError, match='runtime.default_dir'):
            _compiled(tmp_path, f'bad{index}', {'runtime': {'default_dir': bad}})


def test_runtime_pass_env_names_or_a_lone_star(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).pass_env == []
    assert load_config(_compiled(tmp_path, 'b', {'runtime': {'pass_env': ['HASS_URL']}})).pass_env == ['HASS_URL']
    assert load_config(_compiled(tmp_path, 'c', {'runtime': {'pass_env': ['*']}})).pass_env == ['*']
    for index, bad in enumerate((['*', 'HASS_URL'], ['HASS-URL'], ['AWS_*'], 'HASS_URL')):
        with pytest.raises(ValueError, match='runtime.pass_env'):
            _compiled(tmp_path, f'bad{index}', {'runtime': {'pass_env': bad}})


def test_app_bind(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).app_bind == '0.0.0.0'
    for index, address in enumerate(('127.0.0.1', '::1', '192.168.1.5')):
        assert load_config(_compiled(tmp_path, f'ok{index}', {'app': {'bind': address}})).app_bind == address
    for index, bad in enumerate(('localhost', '127.0.0.1:9420', '', 9420)):
        with pytest.raises(ValueError, match='app.bind'):
            _compiled(tmp_path, f'bad{index}', {'app': {'bind': bad}})


def test_app_auth(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).app_auth == 'access'
    assert load_config(_compiled(tmp_path, 'b', {'app': {'auth': 'access'}})).app_auth == 'access'
    local = load_config(_compiled(tmp_path, 'c', {'app': {'auth': 'local', 'bind': '127.0.0.1'}}))
    assert local.app_auth == 'local' and local.app_bind == '127.0.0.1'
    for index, bad in enumerate(('none', 'token', True)):
        with pytest.raises(ValueError, match='app.auth'):
            _compiled(tmp_path, f'bad{index}', {'app': {'auth': bad, 'bind': '127.0.0.1'}})


def test_local_auth_needs_a_loopback_bind(tmp_path):
    assert load_config(_compiled(tmp_path, 'v6', {'app': {'auth': 'local', 'bind': '::1'}})).app_auth == 'local'
    for index, app in enumerate(({'auth': 'local'}, {'auth': 'local', 'bind': '0.0.0.0'},
                                 {'auth': 'local', 'bind': '192.168.1.5'})):
        with pytest.raises(ValueError, match='app.auth: local needs app.bind 127.0.0.1 or ::1'):
            _compiled(tmp_path, f'bad{index}', {'app': app})
    access = {'team_domain': 'team.cloudflareaccess.com', 'aud': 'aud'}
    with pytest.raises(ValueError, match='app.auth: local takes no app.access'):
        _compiled(tmp_path, 'both', {'app': {'auth': 'local', 'bind': '127.0.0.1', 'access': access}})


def test_app_push(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).app_push is True
    assert load_config(_compiled(tmp_path, 'b', {'app': {'push': False}})).app_push is False
    with pytest.raises(ValueError, match='app.push'):
        _compiled(tmp_path, 'c', {'app': {'push': 'no'}})


def test_schedules_are_on_unless_turned_off(tmp_path):
    assert load_config(_compiled(tmp_path, 'a')).schedules_enabled is True
    assert load_config(_compiled(tmp_path, 'b', {'schedules': {'enabled': False}})).schedules_enabled is False
    assert load_config(_compiled(tmp_path, 'c', {'schedules': {}})).schedules_enabled is True
    with pytest.raises(ValueError, match='schedules.enabled'):
        _compiled(tmp_path, 'd', {'schedules': {'enabled': 'no'}})
    with pytest.raises(ValueError, match='schedules.max: unknown field'):
        _compiled(tmp_path, 'e', {'schedules': {'max': 1}})


@pytest.mark.parametrize('key', ['titles', 'router'])
def test_titles_and_the_router_are_on_unless_turned_off(tmp_path, key):
    """The extra one-shot calls a message starts: a conversation's title, and where a message without a topic goes."""
    field = f'{key}_enabled'
    assert getattr(load_config(_compiled(tmp_path, 'a')), field) is True
    assert getattr(load_config(_compiled(tmp_path, 'b', {key: {'enabled': False}})), field) is False
    with pytest.raises(ValueError, match=f'{key}.enabled'):
        _compiled(tmp_path, 'c', {key: {'enabled': 1}})
    with pytest.raises(ValueError, match=f'{key}.model: unknown field'):
        _compiled(tmp_path, 'd', {key: {'model': 'haiku'}})


def test_embeds(tmp_path):
    """An embed: its topic, and the embedding app's context and replies endpoints, whose headers keep their
    ``${VAR}`` references (filled at each request, as MCP servers' are)."""
    assert load_config(_compiled(tmp_path, 'a')).embeds == {}
    config = load_config(_compiled(tmp_path, 'b', {'embeds': {
        'shop-2': {'topic': 't_abc', 'context': {'url': 'https://app.example/claub/context',
                                                  'headers': {'Authorization': 'Bearer ${APP_TOKEN}'}},
                   'replies': {'url': 'http://app.example/claub/reply', 'timeout': 5}},
        'bare': {'topic': 't_def'},
    }}))
    assert config.embeds == {
        'shop-2': {'topic': 't_abc',
                   'context': {'url': 'https://app.example/claub/context',
                               'headers': {'Authorization': 'Bearer ${APP_TOKEN}'}, 'timeout': 20},
                   'replies': {'url': 'http://app.example/claub/reply', 'headers': {}, 'timeout': 5}},
        'bare': {'topic': 't_def', 'context': None, 'replies': None},
    }


@pytest.mark.parametrize('embeds,message', [
    ([], 'embeds: must be a mapping'),
    ({'Shop': {'topic': 't'}}, 'embeds.Shop: a name of lower-case letters, digits and -'),
    ({'app': {'topic': 't'}}, 'embeds.app: a connector'),
    ({'shop': {}}, 'embeds.shop.topic: must be a nonempty string'),
    ({'shop': {'topic': 't', 'colour': 'red'}}, 'embeds.shop.colour: unknown field'),
    ({'shop': {'topic': 't', 'context': {'url': 'ftp://x'}}}, 'embeds.shop.context.url: must be an HTTP'),
    ({'shop': {'topic': 't', 'context': {}}}, 'embeds.shop.context.url: must be a nonempty string'),
    ({'shop': {'topic': 't', 'replies': {'url': 'https://x', 'timeout': 0}}}, 'embeds.shop.replies.timeout'),
    ({'shop': {'topic': 't', 'replies': {'url': 'https://x', 'timeout': True}}}, 'embeds.shop.replies.timeout'),
    ({'shop': {'topic': 't', 'replies': {'url': 'https://x', 'headers': {'A': 1}}}}, 'embeds.shop.replies.headers.A'),
    ({'shop': {'topic': 't', 'replies': {'url': 'https://x', 'method': 'PUT'}}}, 'embeds.shop.replies.method: unknown'),
])
def test_embeds_are_checked(tmp_path, embeds, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        compile_source(tmp_path, {'embeds': embeds})


def test_always_load_reaches_the_mcp_file_as_claude_codes_flag():
    from claude_assistant.claub_config import _servers
    http = {'transport': 'http', 'url': 'https://example.com/mcp'}
    out = _servers({'home': {**http, 'always_load': True}, 'mail': {**http, 'always_load': False}, 'web': http},
                   'mcp_servers')['mcpServers']
    assert out['home']['alwaysLoad'] is True
    assert 'alwaysLoad' not in out['mail'] and 'alwaysLoad' not in out['web']
    with pytest.raises(ValueError, match='mcp_servers.home.always_load'):
        _servers({'home': {**http, 'always_load': 'yes'}}, 'mcp_servers')
