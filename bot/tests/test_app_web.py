"""The web app's static files, served by the app connector beside /app/v2 (``app.web``)."""
from __future__ import annotations

import pytest

from tests.fakes import V2Harness


@pytest.fixture
def web(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>Claub</title>")
    (root / "sw.js").write_text("self.addEventListener('fetch', () => {});")
    (root / "manifest.webmanifest").write_text('{"name": "Claub"}')
    (root / "assets" / "app-3f2a.js").write_text("console.log('hi')")
    (tmp_path / "secret.txt").write_text("not served")
    return root


@pytest.fixture
def h(tmp_path, monkeypatch, web):
    harness = V2Harness(tmp_path / "instance", monkeypatch, web_root=web)
    yield harness
    harness.close()


def test_the_web_app_is_served_with_its_cache_rules(h) -> None:
    index = h.client.get("/", headers=h.headers)
    assert index.status_code == 200 and "<title>Claub</title>" in index.text
    assert index.headers["content-type"].startswith("text/html") and index.headers["cache-control"] == "no-cache"
    assert h.client.get("/index.html", headers=h.headers).headers["cache-control"] == "no-cache"
    sw = h.client.get("/sw.js", headers=h.headers)
    assert sw.status_code == 200 and sw.headers["cache-control"] == "no-cache"
    assert "javascript" in sw.headers["content-type"] and sw.headers["service-worker-allowed"] == "/"
    manifest = h.client.get("/manifest.webmanifest", headers=h.headers)
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert manifest.headers["cache-control"] == "no-cache"
    asset = h.client.get("/assets/app-3f2a.js", headers=h.headers)
    assert asset.status_code == 200 and asset.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_no_fallback_to_index_and_no_way_out(h) -> None:
    assert h.client.get("/conversations/c_1", headers=h.headers).status_code == 404
    assert h.client.get("/assets/missing.js", headers=h.headers).status_code == 404
    assert h.client.get("/assets", headers=h.headers).status_code == 404, "a directory is not a file"
    for path in ("/../secret.txt", "/assets/../../secret.txt", "/%2e%2e/secret.txt", "/assets/%2e%2e/%2e%2e/secret.txt",
                 "/..%2fsecret.txt"):
        r = h.client.get(path, headers=h.headers)
        assert r.status_code == 404 and "not served" not in r.text, path


def test_a_link_out_of_the_web_root_is_not_followed(h, web, tmp_path) -> None:
    (web / "assets" / "out.txt").symlink_to(tmp_path / "secret.txt")
    assert h.client.get("/assets/out.txt", headers=h.headers).status_code == 404


def test_in_access_mode_the_files_need_the_access_sign_in(h) -> None:
    assert h.client.get("/").status_code == 401
    assert h.client.get("/assets/app-3f2a.js").status_code == 401


def test_in_token_mode_the_files_are_public(h) -> None:
    from claude_assistant.access import AppAuth, TokenAuth

    h.app.v2.auth = AppAuth("token", token=TokenAuth(h.TOKEN))
    assert h.client.get("/").status_code == 200
    assert h.client.get("/sw.js").status_code == 200


def test_the_api_comes_before_the_files(h, web) -> None:
    (web / "app").mkdir()
    (web / "app" / "v2").mkdir()
    (web / "app" / "v2" / "sync").write_text("shadow")
    r = h.get("/sync")
    assert r.status_code == 200 and r.json()["server"]
    assert h.client.get("/app/v2/nothing", headers=h.headers).status_code == 404
    assert h.client.delete("/app/v2/sync", headers=h.headers).status_code == 405


def test_without_app_web_nothing_is_served_at_the_root(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch)
    try:
        assert h.client.get("/", headers=h.headers).status_code == 404
    finally:
        h.close()


def test_app_web_compiles_from_claub_yaml(tmp_path) -> None:
    import yaml

    from claude_assistant.claub_config import compile_config
    from claude_assistant.config import load_config

    source = tmp_path / "config"
    source.mkdir()
    (source / "claub.yaml").write_text(yaml.safe_dump({"version": 1, "app": {"enabled": True, "url": "https://claub.example.com", "web": "/app/web"}}))
    assert load_config(compile_config(source, tmp_path / "generated")).app_web_root == "/app/web"
    (source / "claub.yaml").write_text(yaml.safe_dump({"version": 1, "app": {"enabled": True, "url": "https://claub.example.com", "web": "web"}}))
    with pytest.raises(ValueError, match="app.web"):
        compile_config(source, tmp_path / "generated2")


def test_local_mode_refuses_a_foreign_host_on_the_api_the_files_and_the_socket(h) -> None:
    from starlette.testclient import WebSocketDenialResponse

    from claude_assistant.access import build_app_auth
    from claude_assistant.config import AssistantConfig
    h.app.v2.auth = build_app_auth(AssistantConfig(app_enabled=True, app_auth="local", app_bind="127.0.0.1"))
    good, evil = {"Host": "localhost:9420"}, {"Host": "rebound.example:9420"}
    assert h.client.get("/app/v2/topics", headers=good).status_code == 200
    assert h.client.get("/", headers=good).status_code == 200
    for path in ("/app/v2/topics", "/"):
        r = h.client.get(path, headers=evil)
        assert r.status_code == 403 and r.json()["error"] == "forbidden_host", path
    with h.client.websocket_connect("/app/v2/events", headers=good):
        pass
    with pytest.raises(WebSocketDenialResponse) as denied:
        with h.client.websocket_connect("/app/v2/events", headers=evil):
            pass
    assert denied.value.status_code == 403
