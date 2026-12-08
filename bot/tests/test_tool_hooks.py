import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[2] / 'hooks'
PUBLIC = 'https://93.184.216.34/page'

# The browser MCP confines its own files and navigation (sleight's guard.py,
# and mcps/browser for files); the WebFetch guard is the remaining hook.


@pytest.fixture
def env():
    return {'PATH': os.environ['PATH']}


def run(script, payload, env, raw=None):
    proc = subprocess.run([sys.executable, str(HOOKS / script)], input=raw if raw is not None else json.dumps(payload),
                          text=True, capture_output=True, env=env)
    return proc.returncode, proc.stderr


@pytest.mark.parametrize('raw', ['', 'not json', '[]', '{}', '{"tool_name": 3, "tool_input": {}}', '{"tool_name": "x", "tool_input": []}', 'null'])
def test_malformed_input_fails_closed(env, raw):
    assert run('webfetch-block-internal.py', None, env, raw=raw)[0] == 2


def test_other_tools_pass_through(env):
    assert run('webfetch-block-internal.py', {'tool_name': 'Bash', 'tool_input': {}}, env)[0] == 0


def fetch(env, url):
    return run('webfetch-block-internal.py', {'tool_name': 'WebFetch', 'tool_input': {'url': url}}, env)[0]


def test_webfetch_allows_public_and_blocks_internal(env):
    assert fetch(env, PUBLIC) == 0
    assert fetch(env, 'http://93.184.216.34') == 0
    for url in ['http://localhost/', 'http://127.0.0.1:9500', 'http://[::1]/', 'http://2130706433/', 'http://0x7f000001/', 'http://[::ffff:192.168.5.2]/',
                'http://192.168.0.1/', 'http://100.64.1.1/', 'http://host.docker.internal:9500/', 'file:///etc/passwd', 'http://127.0.0.1\\@evil.com/', '', 'http:///']:
        assert fetch(env, url) == 2, url
    assert fetch(env, 5) == 2


@pytest.mark.parametrize('url', ['http://host.docker.internal:9500/', 'http://mac-link:9500/status', 'http://MAC-LINK./',
                                 'http://exec-bridge:9501/status', 'http://bridge.claub/', 'https://mac-link.claub:10301/'])
def test_webfetch_blocks_claub_service_names_by_name(env, url):
    # By name, before any lookup: these resolve to private addresses only
    # where Claub runs, and a lookup failure must not be the reason.
    code, err = run('webfetch-block-internal.py', {'tool_name': 'WebFetch', 'tool_input': {'url': url}}, env)
    assert code == 2 and 'is an internal hostname' in err, err
