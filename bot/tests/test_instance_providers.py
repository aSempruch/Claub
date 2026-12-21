"""``providers`` in claub.yaml: the CLIs an instance uses. One not listed is off: its models are not listed, a model of
it is refused, its usage is not kept and no one-shot falls back onto it."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from claude_assistant.features import default_features
from claude_assistant.agent_process import ConfigurationError
from claude_assistant.config import AssistantConfig, load_config
from claude_assistant.process_builder import build_agent_process
from claude_assistant.providers import (
    AGY, CLAUDE, CODEX, PROVIDERS, ModelOption, choose, refusal, triage_fallback_model, triage_model_for,
)
from claude_assistant.subscription_usage import UsageTracker
from tests.fakes import V2Harness
from tests.test_claub_config import compile_source

NO_AGY = (CODEX, CLAUDE)
CLAUDE_ONLY = (CLAUDE,)


# --- claub.yaml ---

def compile_in(tmp_path, name, changes):
    (tmp_path / name).mkdir()
    return compile_source(tmp_path / name, changes)


def test_providers_default_to_every_provider(tmp_path):
    assert load_config(compile_source(tmp_path)).providers == PROVIDERS
    assert AssistantConfig().providers == PROVIDERS


def test_providers_list_the_ones_an_instance_uses_in_routing_order(tmp_path):
    config = load_config(compile_source(tmp_path, {'providers': ['claude', 'codex']}))
    assert config.providers == NO_AGY
    assert load_config(compile_in(tmp_path, 'b', {'providers': ['claude']})).providers == CLAUDE_ONLY


@pytest.mark.parametrize('value', [[], ['codex'], ['agy', 'codex'], ['claude', 'gemini'], ['claude', 'claude'],
                                   'claude', {'claude': True}, [1]])
def test_providers_must_name_known_providers_and_include_claude(tmp_path, value):
    with pytest.raises(ValueError, match='providers: '):
        compile_source(tmp_path, {'providers': value})


def test_providers_belong_to_the_instance_not_a_base(tmp_path):
    source = tmp_path / 'config'
    source.mkdir()
    (source / 'base.yaml').write_text(yaml.safe_dump({'providers': ['claude']}))
    (source / 'claub.yaml').write_text(yaml.safe_dump({'version': 1, 'base': 'base.yaml'}))
    from claude_assistant.claub_config import compile_config
    with pytest.raises(ValueError, match='base.providers: belongs in claub.yaml'):
        compile_config(source, tmp_path / 'out')


@pytest.mark.parametrize('model', ['gemini-4-neon', 'agy/claude-opus-5-5'])
def test_a_model_of_a_provider_left_out_is_a_validation_error(tmp_path, model):
    with pytest.raises(ValueError, match='model: .*antigravity|model: .*agy'):
        compile_source(tmp_path, {'providers': ['claude', 'codex'], 'model': model})
    # Listed, or the setting absent, the same model is fine.
    assert load_config(compile_in(tmp_path, 'a', {'providers': ['claude', 'agy'], 'model': model})).model == model
    assert load_config(compile_in(tmp_path, 'b', {'model': model})).model == model


def test_a_voice_model_of_a_provider_left_out_is_a_validation_error(tmp_path):
    with pytest.raises(ValueError, match=r'voice_models\.gemini: '):
        compile_source(tmp_path, {'providers': ['claude'], 'voice_models': {'gemini': 'gemini-4-hydrogen'}})
    with pytest.raises(ValueError, match=r'voice_models\.claude: '):
        compile_in(tmp_path, 'b', {'providers': ['claude'], 'voice_models': {'claude': 'gpt-6.3-astra'}})
    config = load_config(compile_in(tmp_path, 'c', {'providers': ['claude'], 'voice_models': {'claude': 'haiku'}}))
    assert config.voice_models == {'claude': 'haiku'}


def test_refusal_names_the_cli_and_the_providers_in_use():
    assert refusal('sonnet', CLAUDE_ONLY) is None
    assert refusal(None, CLAUDE_ONLY) is None
    assert refusal('gemini-4-neon', PROVIDERS) is None
    assert refusal('gpt-6.3-astra', NO_AGY) is None
    message = refusal('gemini-4-neon', NO_AGY) or ''
    assert 'gemini-4-neon' in message and 'agy' in message and 'providers: claude, codex' in message
    assert choose(['codex', 'claude'], 'providers') == NO_AGY


# --- a turn that would start a model of a provider left out ---

def test_building_a_process_for_a_provider_left_out_is_refused(tmp_path: Path):
    config = AssistantConfig(model='sonnet', providers=NO_AGY)
    for model in ('gemini-4-neon', 'agy/claude-opus-5-5'):
        with pytest.raises(ConfigurationError, match='does not use'):
            build_agent_process(name='main', workspace=tmp_path, config=config, mcp_configs=[],
                                disallowed_skills=[], model_override=model)
    # The configured model is checked the same way.
    with pytest.raises(ConfigurationError, match='does not use'):
        build_agent_process(name='main', workspace=tmp_path, config=AssistantConfig(model='gpt-6.3-astra',
                            providers=CLAUDE_ONLY), mcp_configs=[], disallowed_skills=[])
    assert build_agent_process(name='main', workspace=tmp_path, config=config, mcp_configs=[], disallowed_skills=[],
                               model_override='gpt-6.3-astra').backend == CODEX.name


def test_a_conversation_set_to_a_model_left_out_is_refused_when_its_process_is_built(tmp_path):
    from claude_assistant.agent_runtime import AgentRuntime
    from claude_assistant.store import Store
    from tests.fakes import make_topics

    store = Store.open(tmp_path / 'data' / 'claub.sqlite3')
    try:
        layout = make_topics(store, tmp_path, ('main',), channels={'main': '100'})
        config = AssistantConfig(model='sonnet', providers=CLAUDE_ONLY)
        runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                               all_skills=[])
        conv = runtime.new_conversation('main', 'chat')
        assert runtime.builder.build_process('main', conv).backend == CLAUDE.name
        runtime.models.set_conversation_model(conv, 'gemini-4-neon')
        with pytest.raises(ConfigurationError, match='gemini-4-neon.*agy.*does not use'):
            runtime.builder.build_process('main', conv)
        # A voice copy's model is held to it as well.
        runtime.models.set_conversation_model(conv, None)
        runtime.models.set_conversation_voice_model(conv, 'gpt-6.3-astra')
        with pytest.raises(ConfigurationError, match='gpt-6.3-astra.*runs on codex, which'):
            runtime.builder.build_process('main', conv, voice=True)
        runtime.archives.close()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_a_refused_turn_keeps_the_conversations_session(tmp_path):
    from claude_assistant.agent_runtime import AgentRuntime
    from claude_assistant.store import Store
    from tests.fakes import make_topics

    store = Store.open(tmp_path / 'data' / 'claub.sqlite3')
    try:
        layout = make_topics(store, tmp_path, ('main',), channels={'main': '100'})
        config = AssistantConfig(model='sonnet', providers=CLAUDE_ONLY)
        runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                               all_skills=[])
        conv = runtime.new_conversation('main', 'chat')
        store.sessions.set(conv, 'sess-1', '/tmp', backend=CLAUDE.name)
        runtime.models.set_conversation_model(conv, 'gemini-4-neon')
        with pytest.raises(ConfigurationError, match='does not use'):
            await runtime._start_agent('main', conv)
        runtime.models.set_conversation_model(conv, 'opus')
        kept = store.sessions.current(conv)
        assert kept is not None and kept.session_id == 'sess-1' and kept.backend == CLAUDE.name
        runtime.archives.close()
    finally:
        store.close()


def test_a_subagent_on_a_model_left_out_is_refused_at_once(tmp_path, monkeypatch):
    from claude_assistant.subagents import SubagentError
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude-home'))
    h = V2Harness(tmp_path, monkeypatch, config={'providers': CLAUDE_ONLY})
    try:
        parent = h.core.runtime.new_conversation('main', 'chat')

        async def start():
            return h.core.subagents.start('main', parent, description='x', prompt='y', model='gpt-6.3-astra')

        with pytest.raises(SubagentError, match='does not use'):
            h.run(start)
    finally:
        h.close()


def test_a_heartbeat_model_of_a_provider_left_out_stops_the_start(tmp_path, monkeypatch):
    from claude_assistant.claub_core import ClaubCore
    from claude_assistant.agent_runtime import AgentRuntime
    from claude_assistant.store import Store
    from tests.fakes import make_topics
    monkeypatch.setenv('CLAUB_SMALL_MODEL', 'gemini-4-hydrogen')
    store = Store.open(tmp_path / 'data' / 'claub.sqlite3')
    try:
        layout = make_topics(store, tmp_path, ('main',), channels={'main': '100'})
        config = AssistantConfig(model='sonnet', providers=CLAUDE_ONLY)
        runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                               all_skills=[])
        with pytest.raises(ValueError, match='CLAUB_SMALL_MODEL: .*does not use'):
            ClaubCore(config=config, runtime=runtime, features=default_features(config))
        runtime.archives.close()
    finally:
        store.close()


# --- the model list ---

@pytest.mark.asyncio
async def test_the_catalog_runs_only_the_clis_in_use_and_cuts_a_saved_list(monkeypatch):
    import claude_assistant.model_catalog as catalog

    asked: list[str] = []

    def lists(name, *options):
        async def list_models(timeout):
            asked.append(name)
            return [ModelOption(v, v) for v in options]
        return list_models

    monkeypatch.setattr(CLAUDE, 'list_models', lists('claude', 'sonnet'))
    monkeypatch.setattr(AGY, 'list_models', lists('agy', 'gemini-4-neon'))
    monkeypatch.setattr(CODEX, 'list_models', lists('codex', 'codex/gpt-6.3-astra'))

    assert [o.value for o in await catalog.list_models(providers=NO_AGY)] == ['sonnet', 'codex/gpt-6.3-astra']
    assert sorted(asked) == ['claude', 'codex']
    asked.clear()
    assert [o.value for o in await catalog.list_models()] == ['sonnet', 'gemini-4-neon', 'codex/gpt-6.3-astra']
    assert sorted(asked) == ['agy', 'claude', 'codex']

    # A catalog saved while agy was in use is cut to the providers in use when it is served, and again after a
    # refresh that fails.
    catalog.clear_cache()
    saved = {'k': json.dumps({'fetched_at': 1e12, 'token_mtime': None, 'models': [
        {'value': 'sonnet', 'label': 'Sonnet'}, {'value': 'gemini-4-neon', 'label': 'Neon'}]})}
    catalog.configure_cache(read=lambda: saved['k'], write=lambda v: saved.__setitem__('k', v))
    monkeypatch.setattr(catalog, '_sign_in_mtime', lambda providers=PROVIDERS: None)
    assert [o.value for o in await catalog.get_models(providers=CLAUDE_ONLY)] == ['sonnet']
    assert [o.value for o in await catalog.get_models()] == ['sonnet', 'gemini-4-neon']

    async def failing(timeout=30, providers=PROVIDERS):
        raise RuntimeError('no claude')

    monkeypatch.setattr(catalog, 'list_models', failing)
    assert [o.value for o in await catalog.get_models(force=True, providers=CLAUDE_ONLY)] == ['sonnet']
    assert [o.value for o in await catalog.warm(force=True, providers=CLAUDE_ONLY)] == ['sonnet']
    catalog.clear_cache()


# --- usage and one-shots ---

def test_usage_of_a_provider_left_out_is_not_kept(tmp_path):
    from tests.test_subscription_usage import AGY_USAGE_PAYLOAD, _event

    path = tmp_path / 'usage.json'
    both = UsageTracker(path, clock=lambda: 100.0)
    both.observe(_event(0.16, 0.58))
    both.observe({'type': 'agy_usage', 'payload': AGY_USAGE_PAYLOAD})
    assert set(both.latest.to_json()['providers']) == {'claude', 'gemini'}

    # Restarted without agy: what the file holds of it is dropped; its events are ignored.
    claude_only = UsageTracker(path, clock=lambda: 200.0, providers=CLAUDE_ONLY)
    assert 'providers' not in claude_only.latest.to_json()
    before = path.read_text()
    claude_only.observe({'type': 'agy_usage', 'payload': AGY_USAGE_PAYLOAD})
    assert path.read_text() == before and 'providers' not in claude_only.latest.to_json()


def test_one_shots_never_fall_back_onto_a_provider_left_out():
    with patch.object(AGY, 'available', return_value=True):
        assert triage_fallback_model('haiku', PROVIDERS) == AGY.triage_model
        assert triage_fallback_model('haiku', NO_AGY) is None
        assert triage_model_for(CLAUDE.triage_model, AGY.name, PROVIDERS) == AGY.triage_model
        assert triage_model_for(CLAUDE.triage_model, AGY.name, NO_AGY) == CLAUDE.triage_model


@pytest.mark.asyncio
async def test_run_one_shot_does_not_retry_on_a_provider_left_out():
    from unittest.mock import AsyncMock

    from claude_assistant.one_shot import run_one_shot
    from tests.test_one_shot import _fake_proc

    notice = b"You've hit your session limit \xc2\xb7 resets 5pm (America/New_York)\n"
    with patch.object(AGY, "available", return_value=True), \
         patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(notice, returncode=1))) as spawn:
        assert await run_one_shot("prompt", model="haiku", providers=NO_AGY) is None
    assert spawn.call_count == 1
