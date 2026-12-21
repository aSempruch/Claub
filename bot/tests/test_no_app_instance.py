"""Review focus 5: an instance that never asked for the app is unchanged by step 4, except its schema version.

Three of the four instances run without ``app.enabled``. For them step 4 must
add the V3 migration and nothing else: no v2 route, no Access key fetch, no
write to their topics, alerts and outreach where they went.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_assistant import access, app_v2


def _main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agents_yaml: str) -> dict:
    from claude_assistant import main

    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "agents.yaml").write_text(agents_yaml)
    monkeypatch.setattr("claude_assistant.instance._resolve_paths", lambda: (tmp_path, config_dir))
    ran: dict = {}

    async def core_run(self) -> None:
        ran["core"] = self

    monkeypatch.setattr("claude_assistant.instance.ClaubCore.run", core_run)
    main.main()
    return ran


def test_an_instance_without_the_app_is_unchanged(monkeypatch, tmp_path) -> None:
    def never(*args, **kwargs):
        raise AssertionError("an instance without the app touched protocol v2")

    monkeypatch.setattr(access.AccessVerifier, "__init__", never)
    monkeypatch.setattr(app_v2.AppV2, "__init__", never)
    monkeypatch.setattr(access, "build_app_auth", never)
    core = _main(monkeypatch, tmp_path, 'app_enabled: false\n')["core"]
    assert [c.name for c in core._connectors] == ["discord"] and core.home.name == "discord"
    store = core.runtime.store
    assert store.db.schema_version == 25
    assert store.db.one("SELECT value FROM meta WHERE key='resolved_defaults'") is None
    assert all("color" not in t.settings for t in store.topics.all()), "no colour is stored without the app"
    assert core.outreach.name == "discord"
    assert not (tmp_path / "data" / "webpush").exists(), "no Web Push key is made without the app"


def test_main_gives_v2_the_access_application_and_needs_no_app_token(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("CLAUB_APP_TOKEN", raising=False)
    monkeypatch.delenv("CLAUB_FCM_CREDENTIALS", raising=False)
    base = 'app_enabled: true\n'
    access_yaml = ("app_access:\n  team_domain: alan.cloudflareaccess.com\n  aud: abc\n  emails: [alan@example.com]\n"
                   "  service_tokens: {e3.access: pixel-9}\n")
    core = _main(monkeypatch, tmp_path, base + access_yaml)["core"]
    [app] = [c for c in core._connectors if c is not core.home]
    assert app.v2.auth.mode == "access" and app.v2.auth.verifier.service_tokens == {"e3.access": "pixel-9"}
    assert app.v2.auth.token is None
