import pytest
from pathlib import Path
from claude_assistant.config import (
    load_config,
    discover_skills,
    AssistantConfig,
)
from tests.fakes import make_topics


def _write_config(tmp_path, body: str):
    p = tmp_path / "agents.yaml"
    p.write_text(body)
    return p


def test_load_minimal_config(tmp_path: Path) -> None:
    config = load_config(_write_config(tmp_path, "model: sonnet\n"))
    assert config.model == "sonnet"
    assert config.on_start == [] and config.on_stop == []


def test_discover_skills_from_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: custom-name\ndescription: A skill\n---\nContent here\n"
    )
    names = discover_skills(tmp_path)
    assert names == ["custom-name"]


def test_discover_skills_falls_back_to_folder_name(tmp_path: Path) -> None:
    skill_dir = tmp_path / "folder-name"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("No frontmatter here\n")
    names = discover_skills(tmp_path)
    assert names == ["folder-name"]


def test_discover_skills_empty_dir(tmp_path: Path) -> None:
    assert discover_skills(tmp_path) == []


def test_discover_skills_nonexistent_dir(tmp_path: Path) -> None:
    assert discover_skills(tmp_path / "nope") == []


def test_discover_skills_multiple(tmp_path: Path) -> None:
    for name in ["alpha", "beta"]:
        d = tmp_path / name
        d.mkdir()
        (d / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    names = discover_skills(tmp_path)
    assert names == ["alpha", "beta"]


def test_effort_global_default(tmp_path: Path) -> None:
    assert load_config(_write_config(tmp_path, "effort: high\n")).effort == "high"
    assert load_config(_write_config(tmp_path, "model: sonnet\n")).effort is None


def test_effort_invalid_value(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="effort must be one of"):
        load_config(_write_config(tmp_path, "effort: turbo\n"))


def test_compact_pct_global_default(tmp_path: Path) -> None:
    assert load_config(_write_config(tmp_path, "compact_pct: 75\n")).compact_pct == 75


def test_compact_pct_invalid_value(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="compact_pct must be an integer between 1 and 100"):
        load_config(_write_config(tmp_path, "compact_pct: 150\n"))


def test_on_start_and_on_stop(tmp_path: Path) -> None:
    config = load_config(_write_config(tmp_path, 'on_start: ["echo global-start"]\non_stop: ["echo global-stop"]\n'))
    assert config.on_start == ["echo global-start"]
    assert config.on_stop == ["echo global-stop"]


# --- heartbeat ---


def _heartbeat(store, tmp_path, body: str, **topic_settings):
    from claude_assistant.config import resolve_heartbeat
    cfg = load_config(_write_config(tmp_path, body))
    make_topics(store, tmp_path)
    topic = store.topics.id_of("main")
    for key, value in topic_settings.items():
        store.topics.set_setting(topic, key, value, actor="test")
    return resolve_heartbeat(cfg, store.topics.resolve(topic))


def test_heartbeat_defaults(tmp_path, store) -> None:
    hb = _heartbeat(store, tmp_path, "model: sonnet\n")
    assert hb.enabled is True
    assert hb.median_minutes == 90


def test_heartbeat_global_override(tmp_path, store) -> None:
    hb = _heartbeat(store, tmp_path, "heartbeat:\n  median_minutes: 120\n")
    assert hb.median_minutes == 120
    assert hb.enabled is True


def test_heartbeat_topic_overrides_global(tmp_path, store) -> None:
    body = "heartbeat:\n  median_minutes: 120\n"
    assert _heartbeat(store, tmp_path, body, heartbeat={"median_minutes": 45}).median_minutes == 45
    gaming = _heartbeat(store, tmp_path, body, heartbeat={"enabled": False})
    assert gaming.enabled is False and gaming.median_minutes == 120


def test_heartbeat_invalid_median_rejected(tmp_path) -> None:
    with pytest.raises(ValueError):
        load_config(_write_config(tmp_path, "heartbeat:\n  median_minutes: 2\n"))


def test_heartbeat_invalid_enabled_rejected(tmp_path) -> None:
    with pytest.raises(ValueError):
        load_config(_write_config(tmp_path, "heartbeat:\n  enabled: sometimes\n"))


def test_work_mode_keys_default(tmp_path: Path) -> None:
    config = load_config(_write_config(tmp_path, "model: sonnet\n"))
    assert config.permission_mode == "acceptEdits" and config.default_dir is None and config.pass_env == []
    assert (config.app_bind, config.app_auth, config.app_push) == ("0.0.0.0", "access", True)


def test_work_mode_keys_load(tmp_path: Path) -> None:
    config = load_config(_write_config(
        tmp_path,
        "permission_mode: auto\ndefault_dir: /home/me/repo\npass_env: ['*']\n"
        "app_bind: 127.0.0.1\napp_auth: local\napp_push: false\n",
    ))
    assert config.permission_mode == "auto" and config.default_dir == "/home/me/repo" and config.pass_env == ["*"]
    assert (config.app_bind, config.app_auth, config.app_push) == ("127.0.0.1", "local", False)


@pytest.mark.parametrize("body,field", [
    ("permission_mode: bypassPermissions\n", "permission_mode"),
    ("default_dir: repo\n", "default_dir"),
    ("default_dir: /a/../b\n", "default_dir"),
    ("pass_env: ['*', 'PATH']\n", "pass_env"),
    ("app_bind: localhost\n", "app_bind"),
    ("app_auth: token\n", "app_auth"),
    ("app_auth: local\n", "app_auth"),
    ("app_auth: local\napp_bind: 0.0.0.0\n", "app_auth"),
    ("app_auth: local\napp_bind: 127.0.0.1\napp_access: {team_domain: t, aud: a}\n", "app_auth"),
    ("app_push: 'no'\n", "app_push"),
])
def test_work_mode_keys_refuse_bad_values(tmp_path: Path, body: str, field: str) -> None:
    with pytest.raises(ValueError, match=field):
        load_config(_write_config(tmp_path, body))
