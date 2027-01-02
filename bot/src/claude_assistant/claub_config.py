"""Compile the versioned public Claub configuration into private runtime assets.

Input is never rewritten; callers own the fresh output directory's lifetime.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

import yaml

from .config import (
    VOICE_MODEL_KEYS,
    check_app_auth,
    check_bind,
    check_directory,
    check_pass_env,
    check_permission_mode,
    load_config,
)
from .claude_process import GENERATED_MARKER
from .embedded_mcp import HARNESS_SERVERS
from .providers import choose


class _StrictLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str):
            raise ValueError('YAML mapping keys must be strings')
        if key in result:
            raise ValueError(f'duplicate YAML key: {key}')
        result[key] = loader.construct_object(value_node)
    return result


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)
_NAME = re.compile(r'[A-Za-z0-9_-]+\Z')
_COMMON = {'model', 'effort', 'compact_pct', 'heartbeat', 'skills', 'hooks', 'instructions', 'tools', 'mcp_servers', 'voice_models', 'voice_name'}
# Top-level fields a shared base file may also set. The version belongs to
# the instance's own claub.yaml.
_SHAREABLE = _COMMON | {'allowed_user_ids', 'files', 'voice_channel_id', 'quiet_hours', 'runtime'}
# Top-level fields only the instance's own claub.yaml may set.
_INSTANCE_ONLY = ('app', 'nightly_commit', 'dictation_words', 'schedules', 'titles', 'router', 'machines', 'providers',
                  'embeds', 'local_models')
# A machine's host: an alias in remote/ssh_config, never an option, a user@ or a path.
_HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')


def _machines(value):
    """A machine's topics run their conversations' CLI and optional MCP commands on *host*.

    A ``private`` machine's conversations run only on the instance's local models (``local_models``) and stay off
    every cloud model and third party (``machines.is_private``)."""
    out = {}
    for name, spec in _object(value, 'machines').items():
        _name(name, 'machines')
        spec = _object(spec, f'machines.{name}', {'host', 'title', 'private', 'isolated', 'mcp_servers'})
        host = _string(spec.get('host'), f'machines.{name}.host')
        if not _HOST.fullmatch(host):
            raise ValueError(f"machines.{name}.host: an SSH host alias (letters, digits, '.', '-' and '_')")
        machine = {'host': host, 'title': _string(spec.get('title', name), f'machines.{name}.title')}
        if 'private' in spec:
            machine['private'] = _boolean(spec['private'], f'machines.{name}.private')
        if 'isolated' in spec:
            machine['isolated'] = _boolean(spec['isolated'], f'machines.{name}.isolated')
        if 'mcp_servers' in spec:
            machine['mcp_servers'] = _servers(spec['mcp_servers'], f'machines.{name}.mcp_servers')['mcpServers']
        out[name] = machine
    return out


# A local model's id: what its server calls it (``local/<id>`` in Claub).
_LOCAL_MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')


def _local_models(value):
    """``local_models``: the instance's own model server (``local_llm``). ``url`` its OpenAI- and Anthropic-compatible
    base (without ``/v1``), ``key`` its bearer key, ``wake`` (optional) a URL POSTed to wake the computer it runs on,
    ``status`` (optional) whether it is a llama-swap gate whose ``/_llm_gate/health``, ``/running`` and
    ``/upstream/<model>/slots`` report progress (default true), and ``models``: id -> {label, context, output, vision}.
    ``key`` and ``wake`` keep their ``${VAR}`` references, filled from the environment when used."""
    value = _object(value, 'local_models', {'url', 'key', 'wake', 'status', 'models'})
    url = _string(value.get('url'), 'local_models.url').rstrip('/')
    if not url.startswith(('http://', 'https://')):
        raise ValueError('local_models.url: must be an HTTP(S) URL')
    out = {'url': url, 'key': _string(value.get('key'), 'local_models.key'),
           'wake': _string(value['wake'], 'local_models.wake') if 'wake' in value else None,
           'status': _boolean(value.get('status', True), 'local_models.status'), 'models': {}}
    models = _object(value.get('models'), 'local_models.models')
    if not models:
        raise ValueError('local_models.models: name at least one model')
    for name, spec in models.items():
        if not _LOCAL_MODEL.fullmatch(name):
            raise ValueError(f'local_models.models.{name}: the id its server uses (letters, digits, ".", "-", "_")')
        spec = _object(spec, f'local_models.models.{name}', {'label', 'context', 'output', 'vision'})
        model = {'label': _string(spec.get('label', name), f'local_models.models.{name}.label')}
        for key, default in (('context', 32768), ('output', 8192)):
            n = spec.get(key, default)
            if type(n) is not int or not 1024 <= n <= 4_000_000:
                raise ValueError(f'local_models.models.{name}.{key}: tokens, a whole number from 1024')
            model[key] = n
        model['vision'] = _boolean(spec.get('vision', False), f'local_models.models.{name}.vision')
        out['models'][name] = model
    return out

# An embed's name: also the connector name of its conversations' links, so never a connector's own.
_EMBED_NAME = re.compile(r'[a-z0-9-]+\Z')
_CONNECTOR_NAMES = ('app', 'discord')
_EMBED_TIMEOUT_S = 20


def _embeds(value):
    """``embeds``: name -> {topic, context, replies}. An embedding app's conversations, one per key of its own, are
    created in *topic*; *context* (optional) is asked before every turn in one, *replies* (optional) told of every
    reply. Their headers keep their ``${VAR}`` references, filled from the environment at each request."""
    out = {}
    for name, spec in _object(value, 'embeds').items():
        if not _EMBED_NAME.fullmatch(name):
            raise ValueError(f'embeds.{name}: a name of lower-case letters, digits and -')
        if name in _CONNECTOR_NAMES:
            raise ValueError(f'embeds.{name}: a connector of Claub has that name; choose another')
        spec = _object(spec, f'embeds.{name}', {'topic', 'context', 'replies'})
        out[name] = {'topic': _string(spec.get('topic'), f'embeds.{name}.topic'),
                     **{hook: _endpoint(spec[hook], f'embeds.{name}.{hook}') if hook in spec else None
                        for hook in ('context', 'replies')}}
    return out


def _endpoint(value, field):
    """An embedding app's endpoint: an HTTP(S) ``url``, its ``headers`` and a ``timeout`` in seconds (1-120)."""
    value = _object(value, field, {'url', 'headers', 'timeout'})
    url = _string(value.get('url'), f'{field}.url')
    if not url.startswith(('http://', 'https://')):
        raise ValueError(f'{field}.url: must be an HTTP(S) URL')
    headers = {key: _string(item, f'{field}.headers.{key}')
               for key, item in _object(value.get('headers', {}), f'{field}.headers').items()}
    timeout = value.get('timeout', _EMBED_TIMEOUT_S)
    if type(timeout) not in (int, float) or not 1 <= timeout <= 120:
        raise ValueError(f'{field}.timeout: seconds, from 1 to 120')
    return {'url': url, 'headers': headers, 'timeout': timeout}


def _object(value, field, keys=None):
    if not isinstance(value, dict):
        raise ValueError(f'{field}: must be a mapping')
    if any(not isinstance(key, str) for key in value):
        raise ValueError(f'{field}: keys must be strings')
    if keys is not None:
        for key in value:
            if key not in keys:
                raise ValueError(f'{field}.{key}: unknown field')
    return value


def _string(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field}: must be a nonempty string')
    return value


def _strings(value, field):
    if not isinstance(value, list):
        raise ValueError(f'{field}: must be a list of strings')
    return [_string(item, field) for item in value]


def _boolean(value, field):
    if type(value) is not bool:
        raise ValueError(f'{field}: must be a boolean')
    return value


def _name(value, field):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f'{field}: must contain only letters, digits, underscore or hyphen')
    return value


def _server_name(value, field):
    _name(value, field)
    if '__' in value:
        raise ValueError(f'{field}: MCP server names cannot contain double underscores')
    return value


def _inside(source, relative, field):
    _string(relative, field)
    candidate = source / relative
    if Path(relative).is_absolute() or '..' in Path(relative).parts or not candidate.resolve().is_relative_to(source):
        raise ValueError(f'{field}: path must remain inside config')
    return candidate


def _instructions(source, raw, default, field):
    path = _inside(source, raw.get('instructions', default), field)
    if not path.exists() and 'instructions' not in raw:
        return ''
    if not path.is_file():
        raise ValueError(f'{field}: instruction file does not exist')
    return path.read_text()


def _servers(raw, field):
    result = {}
    for name, value in _object(raw, field).items():
        _server_name(name, field)
        if name in HARNESS_SERVERS:
            raise ValueError(f'{field}.{name}: built in, Claub gives each process its own entry; delete it')
        context = f'{field}.{name}'
        value = _object(value, context)
        transport = value.get('transport')
        if transport not in ('stdio', 'http'):
            raise ValueError(f'{context}.transport: must be stdio or http')
        fields = {'transport', 'always_load'} | ({'command', 'args', 'env'} if transport == 'stdio' else {'url', 'headers'})
        _object(value, context, fields)
        connection = {'type': transport}
        required = 'command' if transport == 'stdio' else 'url'
        connection[required] = _string(value.get(required), f'{context}.{required}')
        if transport == 'http' and not connection['url'].startswith(('http://', 'https://')):
            raise ValueError(f'{context}.url: must be an HTTP(S) URL')
        for key, item in value.items():
            where = f'{context}.{key}'
            if key in {'transport', required}:
                continue
            if key == 'always_load':
                if _boolean(item, where):
                    connection['alwaysLoad'] = True  # Claude Code's own name for it
            elif key in {'env', 'headers'}:
                connection[key] = {k: _string(v, f'{where}.{k}') for k, v in _object(item, where).items()}
            elif key == 'args':
                connection[key] = _strings(item, where)
            else:
                connection[key] = _string(item, where)
        result[name] = connection
    return {'mcpServers': result}


def _tools(raw, field):
    _object(raw, field, {'mcp', 'web_search', 'web_fetch', 'delegation'})
    allow, deny = [], []
    for key, native in [('web_search', 'WebSearch'), ('web_fetch', 'WebFetch'), ('delegation', 'Agent')]:
        enabled = _boolean(raw.get(key, False), f'{field}.{key}')
        (allow if enabled else deny).append(native)
    mcp = _object(raw.get('mcp', {}), f'{field}.mcp', {'allow', 'deny'})
    for action, output in [('allow', allow), ('deny', deny)]:
        for server, names in _object(mcp.get(action, {}), f'{field}.mcp.{action}').items():
            _server_name(server, f'{field}.mcp.{action}')
            for tool in _strings(names, f'{field}.mcp.{action}.{server}'):
                if tool != '*':
                    _name(tool, f'{field}.mcp.{action}.{server}')
                output.append(f'mcp__{server}__{tool}')
    return allow, deny


def _common(raw, context):
    result = {}
    for key in ('model', 'effort'):
        if key in raw:
            result[key] = _string(raw[key], f'{context}.{key}')
    if 'voice_models' in raw:
        models = _object(raw['voice_models'], f'{context}.voice_models', set(VOICE_MODEL_KEYS))
        result['voice_models'] = {key: _string(value, f'{context}.voice_models.{key}') for key, value in models.items()}
    if 'voice_name' in raw:
        result['voice_name'] = _string(raw['voice_name'], f'{context}.voice_name')
    if 'compact_pct' in raw:
        value = raw['compact_pct']
        if type(value) is not int or not 1 <= value <= 100:
            raise ValueError(f'{context}.compact_pct: must be an integer between 1 and 100')
        result['compact_pct'] = value
    if 'heartbeat' in raw:
        result['heartbeat'] = _object(raw['heartbeat'], f'{context}.heartbeat', {'enabled', 'median_minutes'})
    if 'skills' in raw:
        result['allowed_skills'] = _strings(raw['skills'], f'{context}.skills')
    hooks = _object(raw.get('hooks', {}), f'{context}.hooks', {'start', 'stop', 'pre_tool_use'})
    for key in ('start', 'stop'):
        if key in hooks:
            result[{'start': 'on_start', 'stop': 'on_stop'}[key]] = _strings(hooks[key], f'{context}.hooks.{key}')
    return result


def _pre_tool_hooks(raw):
    entries = _object(raw.get('hooks', {}), 'config.hooks').get('pre_tool_use', [])
    if not isinstance(entries, list):
        raise ValueError('config.hooks.pre_tool_use: must be a list')
    compiled = []
    for index, entry in enumerate(entries):
        field = f'config.hooks.pre_tool_use[{index}]'
        entry = _object(entry, field, {'tools', 'command'})
        names = _strings(entry.get('tools'), f'{field}.tools')
        if not names:
            raise ValueError(f'{field}.tools: must not be empty')
        for name in names:
            if not re.fullmatch(r'mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+|[A-Z][A-Za-z]*', name):
                raise ValueError(f'{field}.tools: expected exact MCP tool names or built-in tool names such as WebFetch')
        command = _string(entry.get('command'), f'{field}.command')
        compiled.append({'matcher': '^(?:' + '|'.join(re.escape(name) for name in names) + ')$',
                         'hooks': [{'type': 'command', 'command': command}]})
    return compiled


def _load_yaml(path, field):
    try:
        return yaml.load(path.read_text(), Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f'{field}: invalid YAML: {exc}') from exc


def _layer(base, instance, field):
    """Lay instance values over base ones.

    Mappings merge key by key, lists keep the base items first and add the
    instance's new ones, and any other instance value replaces the base's.
    """
    if isinstance(base, dict) and isinstance(instance, dict):
        merged = dict(base)
        for key, value in instance.items():
            merged[key] = _layer(base[key], value, f'{field}.{key}') if key in base else value
        return merged
    if isinstance(base, list) and isinstance(instance, list):
        return base + [item for item in instance if item not in base]
    if isinstance(base, (dict, list)) or isinstance(instance, (dict, list)):
        raise ValueError(f'{field}: claub.yaml and its base give different kinds of value')
    return instance


def _with_base(source, raw):
    """Apply the optional `base` file: shared settings several instances layer under their own."""
    if not isinstance(raw, dict) or 'base' not in raw:
        return raw
    path = _inside(source, raw['base'], 'base')
    if not path.is_file():
        raise ValueError('base: file does not exist')
    base = _object(_load_yaml(path, 'base'), 'base')
    # The app connector is one instance's own (its token, port and phone), never shared.
    for key in ('version', 'base', *_INSTANCE_ONLY):
        if key in base:
            raise ValueError(f'base.{key}: belongs in claub.yaml, not in a base file')
    _object(base, 'base', _SHAREABLE)
    return _layer(base, {key: value for key, value in raw.items() if key != 'base'}, 'config')




def _app_v2(app):
    """Protocol v2's keys of ``app``: who may call it (``access``, or ``auth: local``), the oldest clients,
    where it listens (``bind``) and whether it pushes (``push``)."""
    out = {}
    if 'access' in app:
        out['app_access'] = _access(app['access'])
    if 'min_clients' in app:
        mins = _object(app['min_clients'], 'app.min_clients')
        for name, build in mins.items():
            if type(build) is not int or build < 0:
                raise ValueError(f'app.min_clients.{name}: a build number')
        out['app_min_clients'] = dict(mins)
    if 'web' in app:
        web = _string(app['web'], 'app.web')
        if not web.startswith('/'):
            raise ValueError('app.web: an absolute path (the web app\'s built files inside the container)')
        out['app_web_root'] = web
    if 'url' in app:
        out['app_url'] = _origin(app['url'])
    if 'bind' in app:
        out['app_bind'] = check_bind(app['bind'], 'app.bind')
    if 'auth' in app:
        out['app_auth'] = check_app_auth(app['auth'], out.get('app_bind', '0.0.0.0'), out.get('app_access'), 'app.auth')
    if 'push' in app:
        out['app_push'] = _boolean(app['push'], 'app.push')
    return out


def _access(value):
    """``app.access``: the login in front of the app, Authentik (it names an ``issuer``) or Cloudflare Access."""
    at = 'app.access'
    authentik = isinstance(value, dict) and 'issuer' in value
    required, devices = (('issuer', 'aud', 'secret'), 'service_accounts') if authentik else (
        ('team_domain', 'aud'), 'service_tokens')
    access = _object(value, at, {*required, 'emails', devices})
    for key in required:
        if key not in access:
            raise ValueError(f'{at}.{key}: required')
    out = {key: _string(access[key], f'{at}.{key}') for key in required}
    if authentik and not out['issuer'].startswith('https://'):
        raise ValueError(f'{at}.issuer: an https URL, as in the provider\'s OpenID configuration')
    if authentik and not re.fullmatch(r'\$\{[A-Z][A-Z0-9_]*\}', out['secret']):
        raise ValueError(f'{at}.secret: name its environment variable, as ${{VAR}}; never the secret itself')
    names = _object(access.get(devices, {}), f'{at}.{devices}')
    for key, name in names.items():
        if not authentik and not key.endswith('.access'):
            raise ValueError(f'{at}.{devices}.{key}: a service token Client ID ends in .access')
        if isinstance(name, dict):
            limited = _object(name, f'{at}.{devices}.{key}', {'device', 'embed'})
            for part in ('device', 'embed'):
                _string(limited.get(part), f'{at}.{devices}.{key}.{part}')
        else:
            _string(name, f'{at}.{devices}.{key}')
    return {**out, 'emails': _strings(access.get('emails', []), f'{at}.emails'), devices: dict(names)}


def _check_device_embeds(compiled):
    """Each ``app.access`` device limited to an embed names one of the instance's ``embeds``."""
    access = compiled.get('app_access') or {}
    for kind in ('service_accounts', 'service_tokens'):
        for key, device in access.get(kind, {}).items():
            if isinstance(device, dict) and device['embed'] not in compiled.get('embeds', {}):
                raise ValueError(f'app.access.{kind}.{key}.embed: embeds has no {device["embed"]}')


def _origin(value):
    """``app.url``: the instance's public origin (``https://host``, no path), normalised as a browser sends
    ``Origin``: lower case, no trailing slash, no default port."""
    bad = ValueError('app.url: the public origin, such as https://claub.example.com (no path)')
    parts = urlsplit(_string(value, 'app.url').strip())
    try:
        port = parts.port
    except ValueError:
        raise bad from None
    if (parts.scheme not in ('https', 'http') or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ('', '/') or parts.query or parts.fragment):
        raise bad
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    default = {'https': 443, 'http': 80}[parts.scheme]
    return f'{parts.scheme}://{host}' + (f':{port}' if port not in (None, default) else '')


def compile_config(source_dir: Path, output_dir: Path) -> Path:
    """Validate claub.yaml and emit private adapter assets; return the compiled config (agents.yaml)."""
    source, output = source_dir.resolve(), output_dir.resolve()
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('output_dir must be separate from source config')
    if output.exists() and any(output.iterdir()):
        raise ValueError('output_dir must be empty')
    raw = _with_base(source, _load_yaml(_inside(source, 'claub.yaml', 'claub.yaml'), 'claub.yaml'))
    _object(raw, 'config', _SHAREABLE | {'version', *_INSTANCE_ONLY})
    if type(raw.get('version')) is not int or raw['version'] != 1:
        raise ValueError('version: must be integer 1')
    compiled = _common(raw, 'config')
    if 'app' in raw:
        app = _object(raw['app'], 'app', {'enabled', 'access', 'min_clients', 'web', 'url', 'bind', 'auth', 'push'})
        compiled['app_enabled'] = _boolean(app.get('enabled', False), 'app.enabled')
        compiled.update(_app_v2(app))
        if compiled['app_enabled'] and 'app_url' not in compiled:
            raise ValueError('app.url: required with app.enabled (the public origin, such as https://claub.example.com)')
    if 'schedules' in raw:
        # Instance-only: the scheduler, the schedules tools and the reminders (reach) that fire on their own.
        schedules = _object(raw['schedules'], 'schedules', {'enabled'})
        compiled['schedules_enabled'] = _boolean(schedules.get('enabled', True), 'schedules.enabled')
    for key in ('titles', 'router'):
        # Instance-only: the extra one-shot calls a message starts (thread_titles, message_router).
        if key in raw:
            switch = _object(raw[key], key, {'enabled'})
            compiled[f'{key}_enabled'] = _boolean(switch.get('enabled', True), f'{key}.enabled')
    if 'nightly_commit' in raw:
        # Instance-only (never in a base): this instance's repository gets the nightly notes commit.
        compiled['nightly_commit'] = _boolean(raw['nightly_commit'], 'nightly_commit')
    if 'providers' in raw:
        # Instance-only: the CLIs conversations run on (the model catalog, usage and one-shot fallbacks follow).
        compiled['providers'] = [p.name for p in choose(raw['providers'], 'providers')]
    if 'machines' in raw:
        # Instance-only: the machines whose topic trees run on another computer (Topics.ensure_machine).
        compiled['machines'] = _machines(raw['machines'])
    if 'embeds' in raw:
        # Instance-only: the embedding apps whose conversations live in a topic (embeds.py).
        compiled['embeds'] = _embeds(raw['embeds'])
    _check_device_embeds(compiled)
    if 'local_models' in raw:
        # Instance-only: its own model server (local_llm.py), whose models are ``local/<id>``.
        compiled['local_models'] = _local_models(raw['local_models'])
    if 'dictation_words' in raw:
        # Instance-only: the words the app's dictation should expect (dictation.vocabulary).
        compiled['dictation_words'] = _strings(raw['dictation_words'], 'dictation_words')
    if 'voice_channel_id' in raw:
        compiled['voice_channel_id'] = _string(raw['voice_channel_id'], 'voice_channel_id')
    if 'allowed_user_ids' in raw:
        compiled['allowed_user_ids'] = _strings(raw['allowed_user_ids'], 'allowed_user_ids')
    if 'quiet_hours' in raw:
        compiled['quiet_hours'] = _object(raw['quiet_hours'], 'quiet_hours', {'start', 'end', 'timezone'})
    host = False
    if 'runtime' in raw:
        runtime = _object(raw['runtime'], 'runtime',
                          {'max_processes', 'pass_env', 'claude_config', 'permission_mode', 'default_dir'})
        if runtime.get('claude_config', 'generated') not in ('generated', 'host'):
            raise ValueError('runtime.claude_config: must be generated or host')
        host = runtime.get('claude_config') == 'host'
        if 'permission_mode' in runtime:
            compiled['permission_mode'] = check_permission_mode(runtime['permission_mode'], 'runtime.permission_mode')
        if 'default_dir' in runtime:
            compiled['default_dir'] = check_directory(runtime['default_dir'], 'runtime.default_dir')
        if 'max_processes' in runtime:
            value = runtime['max_processes']
            if type(value) is not int or not 1 <= value <= 64:
                raise ValueError('runtime.max_processes: must be an integer between 1 and 64')
            compiled['max_processes'] = value
        if 'pass_env' in runtime:
            compiled['pass_env'] = check_pass_env(runtime['pass_env'], 'runtime.pass_env')
    if host:
        # Processes run on the user's own Claude Code config: these compile only into the
        # settings a host-config process is never given.
        unused = [key for key in ('tools', 'files') if key in raw]
        if 'pre_tool_use' in raw.get('hooks', {}):
            unused.append('hooks.pre_tool_use')
        if unused:
            raise ValueError(f"runtime.claude_config: host: {', '.join(unused)} apply only to generated config; "
                             'set them in your Claude Code settings')
    allow, deny = _tools(raw.get('tools', {}), 'tools')
    files = _object(raw.get('files', {}), 'files', {'read', 'write', 'deny', 'additional_directories'})
    extra_dirs = _strings(files.get('additional_directories', []), 'files.additional_directories')
    if any(not Path(path).is_absolute() or '..' in Path(path).parts for path in extra_dirs):
        raise ValueError('files.additional_directories: expected absolute paths without parent traversal')
    read = _boolean(files.get('read', True), 'files.read')
    write = _boolean(files.get('write', True), 'files.write')
    if write and not read:
        raise ValueError('files: write requires read')
    for enabled, names in [(read, ['Read', 'Glob', 'Grep']), (write, ['Write', 'Edit'])]:
        (allow if enabled else deny).extend(names)
    workspace_denies = []
    for pattern in _strings(files.get('deny', []), 'files.deny'):
        if (len(pattern) > 4095 or '~' in pattern or pattern.startswith(('/', '~', '!')) or '..' in Path(pattern).parts
                or any(char in pattern for char in '\\${}[]():\x00\n\r') or pattern in ('.', './')):
            raise ValueError('files.deny: expected a workspace-relative glob using * or ?')
        pattern = Path(pattern).as_posix()
        workspace_denies.append(pattern)
        deny.extend(f'{tool}(/{pattern})' for tool in ['Read', 'Write', 'Edit', 'Glob', 'Grep'])
    settings = {'permissions': {'allow': allow, 'deny': deny}}
    if extra_dirs:
        settings['permissions']['additionalDirectories'] = extra_dirs
    pre_tool_hooks = _pre_tool_hooks(raw)
    if pre_tool_hooks:
        settings['hooks'] = {'PreToolUse': pre_tool_hooks}
    assets = {'workspace-policy.json': json.dumps({'deny': workspace_denies}, indent=2),
              'CLAUDE.md': _instructions(source, raw, 'INSTRUCTIONS.md', 'instructions'),
              'mcp.json': json.dumps(_servers(raw.get('mcp_servers', {}), 'mcp_servers'), indent=2),
              'settings.json': json.dumps(settings, indent=2)}
    skills = _inside(source, 'skills', 'skills')
    if skills.is_symlink():
        raise ValueError('skills: directory symlinks are unsupported')
    if skills.exists():
        if not skills.is_dir():
            raise ValueError('skills: expected directory')
        # Reject symlinks altogether in copied trees, avoiding cycles and escape.
        for path in skills.rglob('*'):
            if path.is_symlink():
                raise ValueError(f'skills: symlinks are unsupported; files must be inside config: {path.name}')
            if not (path.is_file() or path.is_dir()):
                raise ValueError(f'skills: unsupported file: {path.name}')
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    output.chmod(0o700)
    generated = output / 'agents.yaml'
    generated.write_text(yaml.safe_dump(compiled, sort_keys=False))
    try:
        load_config(generated)
    except ValueError:
        generated.unlink()
        raise
    for relative, content in assets.items():
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    if skills.exists():
        shutil.copytree(skills, output / 'skills')
    if not host:
        # The one thing that tells a process its config is generated (``AgentProcess._build_command``).
        (output / GENERATED_MARKER).write_text('1\n')
    for path in output.rglob('*'):
        path.chmod(0o700 if path.is_dir() or path.stat().st_mode & 0o111 else 0o600)
    return generated
