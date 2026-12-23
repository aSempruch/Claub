"""Hosted pages: publishing, view tokens, the page files' headers, the page socket and the bridge (``pages``)."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
from pathlib import Path

import pytest
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from claude_assistant import pages as pages_module
from claude_assistant.embedded_mcp import harness_mcp_config
from claude_assistant.features import Pages, default_features, harness_of
from claude_assistant.pages import TOKEN_GRACE_S, PageError, page_csp
from tests.fakes import V2Harness, harness_auth, harness_request

DECK = """<!doctype html>
<html><head><meta charset="utf-8"><title>Q3 &amp; deck</title></head>
<body><script>window.first = typeof window.claub;</script><img src="img/a.png"></body></html>"""


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


@pytest.fixture
def host(h):
    return h.core.feature(Pages).host


@pytest.fixture
def deck(h) -> Path:
    folder = h.core.runtime.layout.agent_dir("main") / "deck"
    (folder / "img").mkdir(parents=True)
    (folder / "index.html").write_text(DECK)
    (folder / "img" / "a.png").write_bytes(b"\x89PNG fake")
    (folder / "notes.md").write_text("# Slide one")
    return folder


def publish(h, path, agent="main", conversation="c_1") -> dict:
    return h.run(h.core.feature(Pages).host.publish, agent, conversation, str(path))


def socket(h, page_id, **headers):
    return h.client.websocket_connect(f"/app/pages/{page_id}/socket", headers={**h.headers, **headers})


# --- Its title, for links to it (protocol 2.46) ---

def test_a_page_s_title_is_read_by_its_id_and_follows_a_republish(h, deck) -> None:
    out = publish(h, deck)
    path = f"/app/v2/pages/{out['id']}"
    assert h.client.get(path).status_code == 401
    r = h.client.get(path, headers=h.headers)
    assert r.status_code == 200 and r.json() == {"id": out["id"], "title": "Q3 & deck"}
    (deck / "index.html").write_text(DECK.replace("Q3", "Q4"))
    publish(h, deck)
    assert h.client.get(path, headers=h.headers).json()["title"] == "Q4 & deck"
    assert h.client.get("/app/v2/pages/nope", headers=h.headers).status_code == 404


# --- Publishing ---

def test_a_folder_is_published_with_its_title_and_link(h, host, deck) -> None:
    out = publish(h, deck)
    assert out["url"] == f"{h.URL}/app/pages/{out['id']}" and out["title"] == "Q3 & deck"
    assert out["updated"] is False and out["viewers"] == 0
    page = h.store.pages.get(out["id"])
    assert page.agent == h.topic("main") and page.source == str(deck.resolve()) and page.version == 1
    assert page.conversation == "c_1" and page.bytes == sum(f.stat().st_size for f in deck.rglob("*") if f.is_file())
    files = h.core.runtime.layout.data_dir / "pages" / out["id"] / "1"
    assert sorted(p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()) == [
        "img/a.png", "index.html", "notes.md"]


def test_the_same_path_keeps_its_page_and_a_relative_path_is_in_the_workspace(h, host, deck) -> None:
    first = publish(h, deck)
    (deck / "index.html").write_text("<title>Second</title>")
    relative = deck.relative_to(h.core.runtime.layout.workspace_dir)
    again = publish(h, relative, conversation="c_2")
    assert again["id"] == first["id"] and again["updated"] is True and again["title"] == "Second"
    page = h.store.pages.get(first["id"])
    assert page.version == 2 and page.conversation == "c_2"
    folder = h.core.runtime.layout.data_dir / "pages" / first["id"]
    assert [p.name for p in folder.iterdir()] == ["2"], "the old version and no staging folder remain"
    other = deck.parent / "other"
    other.mkdir()
    (other / "index.html").write_text("<p>no title</p>")
    assert publish(h, other)["id"] != first["id"]
    assert h.store.pages.get(publish(h, other)["id"]).title == "other"


def test_a_single_html_file_becomes_index_html(h, host, deck) -> None:
    single = deck.parent / "report.html"
    single.write_text("<p>hi</p>")
    out = publish(h, single)
    assert out["title"] == "report"
    files = h.core.runtime.layout.data_dir / "pages" / out["id"] / "1"
    assert [p.name for p in files.iterdir()] == ["index.html"]


@pytest.mark.parametrize("make, message", [
    (lambda d, tmp: tmp / "outside", "outside your folders"),
    (lambda d, tmp: d.parent / ".git", "outside your folders"),
    (lambda d, tmp: d.parent / "missing", "There is no"),
    (lambda d, tmp: d / "notes.md", "must be an HTML file"),
    (lambda d, tmp: d / "img", "has no index.html"),
])
def test_what_cannot_be_published(h, host, deck, tmp_path, make, message) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    (outside / "index.html").write_text("secret")
    git = deck.parent / ".git"
    git.mkdir(exist_ok=True)
    (git / "index.html").write_text("x")
    with pytest.raises(PageError, match=message):
        publish(h, make(deck, tmp_path))


def test_links_and_non_utf8_html_are_refused(h, host, deck, tmp_path) -> None:
    link = deck.parent / "link"
    link.symlink_to(deck)
    with pytest.raises(PageError, match="symbolic link"):
        publish(h, link)
    (deck / "leak").symlink_to(tmp_path / "secret.txt")
    with pytest.raises(PageError, match="symbolic link"):
        publish(h, deck)
    os.unlink(deck / "leak")
    (deck / "slide.html").write_bytes("caf\u00e9".encode("latin-1"))
    with pytest.raises(PageError, match="not UTF-8"):
        publish(h, deck)


def test_a_file_or_folder_swapped_for_a_link_after_the_checks_is_not_copied(h, host, deck, tmp_path) -> None:
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "a.png").write_text("secret")
    real = deck.resolve()
    with os.fdopen(pages_module._open_regular(real / "img" / "a.png"), "rb") as f:
        assert f.read() == b"\x89PNG fake"
    os.rename(real / "img", real / "img-moved")
    (real / "img").symlink_to(tmp_path / "secret")
    with pytest.raises(PageError, match="changed while it was published"):
        pages_module._open_regular(real / "img" / "a.png")
    os.unlink(real / "img")
    (real / "img").mkdir()
    (real / "img" / "a.png").symlink_to(tmp_path / "secret" / "a.png")
    with pytest.raises(PageError, match="changed while it was published"):
        pages_module._open_regular(real / "img" / "a.png")
    os.unlink(real / "img" / "a.png")
    os.mkfifo(real / "img" / "a.png")
    with pytest.raises(PageError, match="not a regular file"):
        pages_module._open_regular(real / "img" / "a.png")


def test_denied_and_hidden_files_are_not_published(h, host, deck) -> None:
    topic = deck.parent
    (topic / "private").mkdir()
    (topic / "private" / "index.html").write_text("<p>private</p>")
    (topic / "memory").mkdir(exist_ok=True)
    (topic / "memory" / "index.md").write_text("notes")
    (topic / ".env").write_text("TOKEN=x")
    (topic / "index.html").write_text("<title>Topic</title>")
    (deck / ".hidden").mkdir()
    (deck / ".hidden" / "x.js").write_text("1")
    (deck / ".env").write_text("TOKEN=x")
    (deck / "img" / "secret.png").write_text("s")
    host.policy = pages_module.FilePolicy(deny=("private/**", "memory", "**/secret.png"))
    out = publish(h, topic)
    files = h.core.runtime.layout.data_dir / "pages" / out["id"] / "1"
    names = sorted(p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file())
    assert names == ["deck/img/a.png", "deck/index.html", "deck/notes.md", "index.html"]
    assert out["skipped"] == [".env", "deck/.env", "deck/.hidden/", "deck/img/secret.png", "memory/", "private/"]
    assert "files.deny" in out["skipped_why"]
    assert "skipped" not in publish(h, deck.parent / "deck" / "index.html")
    with pytest.raises(PageError, match=r"denied to agents \(files.deny\)"):
        publish(h, topic / "private" / "index.html")
    with pytest.raises(PageError, match=r"denied to agents \(files.deny\)"):
        publish(h, topic / "private")
    (topic / ".site").mkdir()
    (topic / ".site" / "index.html").write_text("x")
    with pytest.raises(PageError, match="hidden"):
        publish(h, topic / ".site")
    host.policy = pages_module.FilePolicy(read=False)
    with pytest.raises(PageError, match="files.read"):
        publish(h, deck)


def test_the_file_policy_is_read_from_the_compiled_config(tmp_path) -> None:
    import yaml

    from claude_assistant.claub_config import compile_config

    source = tmp_path / "config"
    source.mkdir()
    (source / "claub.yaml").write_text(yaml.safe_dump({"version": 1, "files": {"deny": ["private/**", "*.key"]}}))
    policy = pages_module.FilePolicy.of(compile_config(source, tmp_path / "out").parent)
    assert policy.read is True and policy.deny == ("private/**", "*.key")
    assert policy.denies("private/a/b.html") and policy.denies("x.key") and not policy.denies("deck/x.key")
    assert not policy.denies("deck/private.html")
    (source / "claub.yaml").write_text(yaml.safe_dump({"version": 1, "files": {"read": False, "write": False}}))
    assert pages_module.FilePolicy.of(compile_config(source, tmp_path / "out2").parent).read is False
    assert pages_module.FilePolicy.of(None) == pages_module.FilePolicy()


def test_the_page_api_is_injected_at_publish_and_files_are_streamed(h, host, deck) -> None:
    out = publish(h, deck)
    stored = (h.core.runtime.layout.data_dir / "pages" / out["id"] / "1" / "index.html").read_text()
    assert "window.claub" in stored and stored.index("window.claub") < stored.index("window.first")
    with socket(h, out["id"]) as ws:
        token = ws.receive_json()["token"]
        r = h.client.get(f"/app/pages/v/{token}/index.html")
    assert r.text == stored and r.headers["content-type"] == "text/html; charset=utf-8"
    assert r.headers["content-length"] == str(len(stored.encode()))


def test_the_instance_total_is_capped_and_only_current_versions_are_kept(h, host, deck, monkeypatch) -> None:
    out = publish(h, deck)
    root = h.core.runtime.layout.data_dir / "pages"
    (root / out["id"] / ".staging-dead").mkdir()
    (root / "00000000-0000-4000-8000-000000000000" / "3").mkdir(parents=True)  # no page: a stopped publish
    other = deck.parent / "other"
    other.mkdir()
    (other / "index.html").write_text("<p>other</p>")
    publish(h, other)
    assert sorted(p.name for p in root.iterdir()) == sorted([out["id"], h.store.pages.by_source(
        h.topic("main"), str(other.resolve())).id])
    assert [p.name for p in (root / out["id"]).iterdir()] == ["1"]
    size = h.store.pages.get(out["id"]).bytes
    monkeypatch.setattr(pages_module, "MAX_TOTAL_BYTES", size + 20)
    publish(h, deck)  # republishing the same page counts only its new size
    (other / "big.bin").write_bytes(b"x" * 100)
    with pytest.raises(PageError, match="at most 0 GB of pages"):
        publish(h, other)


def test_the_size_and_file_limits_are_checked_before_copying(h, host, deck, monkeypatch) -> None:
    monkeypatch.setattr(pages_module, "MAX_PAGE_FILES", 2)
    with pytest.raises(PageError, match="at most 2 files"):
        publish(h, deck)
    monkeypatch.setattr(pages_module, "MAX_PAGE_FILES", 500)
    monkeypatch.setattr(pages_module, "MAX_PAGE_BYTES", 100)
    with pytest.raises(PageError, match="MB"):
        publish(h, deck)
    assert not (h.core.runtime.layout.data_dir / "pages").exists() or not any(
        (h.core.runtime.layout.data_dir / "pages").iterdir())


def test_a_page_belongs_to_its_agent(h, host, deck) -> None:
    out = publish(h, deck)
    assert host.page("main", out["url"]).id == out["id"]
    with pytest.raises(PageError, match="no page"):
        host.page("research", out["id"])
    with pytest.raises(PageError, match="no page"):
        host.state("research", out["id"])


# --- The wrapper, tokens and files ---

def test_the_wrapper_needs_access_and_has_its_own_policy(h, host, deck) -> None:
    out = publish(h, deck)
    assert h.client.get(f"/app/pages/{out['id']}").status_code == 401
    assert h.client.get("/app/pages/wrapper.js").status_code == 401
    r = h.client.get(f"/app/pages/{out['id']}", headers=h.headers)
    assert r.status_code == 200 and "<title>Q3 &amp; deck</title>" in r.text
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert r.headers["cross-origin-opener-policy"] == "same-origin"
    assert f"frame-src {h.URL}/app/pages/v/" in csp and "wss://claub.example.com" in csp
    assert 'sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox"' in r.text
    assert h.client.get("/app/pages/wrapper.js", headers=h.headers).status_code == 200
    assert h.client.get("/app/pages/wrapper.css", headers=h.headers).status_code == 200
    assert h.client.get("/app/pages/wrapper.py", headers=h.headers).status_code == 404
    assert h.client.get("/app/pages/00000000-0000-4000-8000-000000000000", headers=h.headers).status_code == 404


def test_page_files_need_a_live_token_and_carry_the_sandbox_policy(h, host, deck) -> None:
    out = publish(h, deck)
    assert h.client.get(f"/app/pages/v/{'x' * 43}/index.html").status_code == 404
    with socket(h, out["id"]) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and len(hello["token"]) >= 43
        token = hello["token"]
        for path in ("", "index.html", "img/a.png", "notes.md"):
            r = h.client.get(f"/app/pages/v/{token}/{path}")  # no Access sign-in: the Bypass path
            assert r.status_code == 200, path
            assert r.headers["content-security-policy"] == page_csp(h.URL, token)
            assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
            assert r.headers["referrer-policy"] == "no-referrer"
        assert h.client.get(f"/app/pages/v/{token}/img/a.png").headers["content-type"] == "image/png"
        assert h.client.get(f"/app/pages/v/{token}/notes.md").headers["content-type"].startswith("text/markdown")
        for path in ("missing.png", "img", "../1/index.html", "%2e%2e/%2e%2e/%2e%2e/claub.sqlite3"):
            assert h.client.get(f"/app/pages/v/{token}/{path}").status_code == 404, path
    csp = page_csp(h.URL, token)
    own = f"{h.URL}/app/pages/v/{token}/"
    assert csp.startswith("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox;")
    assert "allow-same-origin" not in csp and "allow-forms" not in csp and "allow-top-navigation" not in csp
    assert f"connect-src {own};" in csp and "default-src 'none'" in csp and "'self'" not in csp
    assert "frame-src 'none'" in csp and "form-action 'none'" in csp and f"frame-ancestors {h.URL}" in csp


def test_the_page_api_runs_before_the_pages_own_scripts(h, host, deck) -> None:
    out = publish(h, deck)
    with socket(h, out["id"]) as ws:
        token = ws.receive_json()["token"]
        text = h.client.get(f"/app/pages/v/{token}/index.html").text
    api, own = text.index("window.claub"), text.index("window.first")
    assert text.index("<head>") < api < own and text.startswith("<!doctype html>")
    assert json.dumps(h.URL) in text, "the wrapper's origin is written into the script"
    assert pages_module.inject("<p>x</p>", "<script></script>") == "<script></script><p>x</p>"
    assert pages_module.inject("<!DOCTYPE html><p>x</p>", "<s>") == "<!DOCTYPE html><s><p>x</p>"
    assert pages_module.inject("<html lang=en><body>", "<s>") == "<html lang=en><s><body>"


def test_a_token_lives_ten_minutes_after_its_socket_closes(h, host, deck) -> None:
    out = publish(h, deck)
    now = [1000.0]
    host._clock = lambda: now[0]
    with socket(h, out["id"]) as ws:
        token = ws.receive_json()["token"]
        now[0] += 3600
        assert h.client.get(f"/app/pages/v/{token}/").status_code == 200, "open: no expiry"
    now[0] += TOKEN_GRACE_S - 1
    assert h.client.get(f"/app/pages/v/{token}/").status_code == 200
    now[0] += 2
    assert h.client.get(f"/app/pages/v/{token}/").status_code == 404


def test_after_a_reconnect_the_iframes_old_token_is_bound_again(h, host, deck) -> None:
    out = publish(h, deck)
    other = deck.parent / "other"
    other.mkdir()
    (other / "index.html").write_text("<p>other</p>")
    second = publish(h, other)
    now = [1000.0]
    host._clock = lambda: now[0]
    with socket(h, second["id"]) as ws:
        foreign = ws.receive_json()["token"]
        with socket(h, out["id"]) as first:
            old = first.receive_json()["token"]
        now[0] += TOKEN_GRACE_S + 1  # a long sleep: the old token expired
        assert h.client.get(f"/app/pages/v/{old}/notes.md").status_code == 404
        forgotten = "A" * 43  # what a restart forgot
        with socket(h, out["id"]) as again:
            again.receive_json()
            for token in (old, forgotten, foreign, "short", 7):
                again.send_json({"type": "rebind", "token": token})
            _settle(h, lambda: len(host.viewers(out["id"])[0].kept) == 2)
            assert h.client.get(f"/app/pages/v/{old}/notes.md").status_code == 200
            assert h.client.get(f"/app/pages/v/{forgotten}/notes.md").status_code == 200
            assert h.client.get(f"/app/pages/v/{foreign}/").text == ws_text(h, second, foreign), "still other's"
            assert h.client.get(f"/app/pages/v/{foreign}/notes.md").status_code == 404
        now[0] += TOKEN_GRACE_S + 1
        assert h.client.get(f"/app/pages/v/{old}/notes.md").status_code == 404, "they expire with the viewer"


def ws_text(h, page: dict, token: str) -> str:
    stored = h.core.runtime.layout.data_dir / "pages" / page["id"] / "1" / "index.html"
    return stored.read_text()


def test_a_republish_reloads_every_viewer(h, host, deck) -> None:
    out = publish(h, deck)
    with socket(h, out["id"]) as a, socket(h, out["id"]) as b:
        a.receive_json(), b.receive_json()
        assert publish(h, deck)["viewers"] == 2
        assert a.receive_json() == {"type": "reload"} and b.receive_json() == {"type": "reload"}


# --- The Origin check ---

def test_v2_refuses_a_foreign_or_null_origin(h) -> None:
    assert h.get("/sync").status_code == 200, "no Origin (Android)"
    assert h.get("/sync", headers={"Origin": h.URL}).status_code == 200
    for origin in ("null", "https://evil.example", "https://claub.example.com.evil.example", "http://claub.example.com"):
        r = h.get("/sync", headers={"Origin": origin})
        assert r.status_code == 403 and r.json()["error"] == "forbidden_origin", origin
    with pytest.raises(WebSocketDenialResponse) as denied:
        with h.client.websocket_connect("/app/v2/events", headers={**h.headers, "Origin": "null"}):
            pass
    assert denied.value.status_code == 403


def test_the_page_socket_needs_access_and_this_origin(h, host, deck) -> None:
    out = publish(h, deck)
    for headers, status in (({"Origin": "null"}, 403), ({"Origin": "https://evil.example"}, 403)):
        with pytest.raises(WebSocketDenialResponse) as denied:
            with socket(h, out["id"], **headers):
                pass
        assert denied.value.status_code == status
    with pytest.raises(WebSocketDenialResponse) as denied:
        with h.client.websocket_connect(f"/app/pages/{out['id']}/socket"):
            pass
    assert denied.value.status_code == 401
    with pytest.raises(WebSocketDenialResponse) as denied:
        with socket(h, "00000000-0000-4000-8000-000000000000"):
            pass
    assert denied.value.status_code == 404
    with socket(h, out["id"], Origin=h.URL) as ws:
        assert ws.receive_json()["type"] == "hello"


# --- State, viewers and actions ---

def test_page_state_reads_the_active_viewer(h, host, deck) -> None:
    out = publish(h, deck)
    with pytest.raises(PageError, match="None of your pages is open"):
        host.state("main")
    now = [1000.0]
    host._clock = lambda: now[0]
    with socket(h, out["id"]) as a:
        a.receive_json()
        a.send_json({"type": "state", "state": {"slide": 3, "of": 12}})
        a.send_json({"type": "actions", "list": [{"name": "next", "description": "next slide"}, {"name": "bad name"}]})
        _settle(h, lambda: host.viewers(out["id"])[0].actions)
        now[0] += 1
        with socket(h, out["id"]) as b:
            b.receive_json()
            b.send_json({"type": "state", "state": {"slide": 7, "of": 12}})
            _settle(h, lambda: host.viewers(out["id"])[1].state is not None)
            state = host.state("main")
            assert state["state"] == {"slide": 7, "of": 12} and state["viewer"]["viewers"] == 2, "b opened last"
            assert state["viewer"]["visible"] is True
            b.send_json({"type": "active", "visible": False})
            _settle(h, lambda: host.state("main")["state"] == {"slide": 3, "of": 12})  # a visible tab wins
            a.send_json({"type": "active", "visible": False})
            _settle(h, lambda: host.state("main")["state"] == {"slide": 7, "of": 12})  # none visible: b, latest
            assert host.state("main")["viewer"]["visible"] is False
            now[0] += 1
            a.send_json({"type": "active"})
            _settle(h, lambda: host.state("main")["state"] == {"slide": 3, "of": 12})
            state = host.state("main", out["url"])
            assert state["actions"] == [{"name": "next", "description": "next slide"}]
            assert state["viewer"]["open"] is True and state["title"] == "Q3 & deck" and state["url"] == out["url"]
        _settle(h, lambda: len(host.viewers(out["id"])) == 1)
    _settle(h, lambda: not host.viewers(out["id"]))
    closed = host.state("main", out["id"])
    assert closed["viewer"]["open"] is False and closed["viewer"]["closed_at"]
    assert closed["state"] == {"slide": 3, "of": 12} or closed["state"] == {"slide": 7, "of": 12}
    with pytest.raises(PageError, match="None of your pages is open"):
        host.state("main")
    with pytest.raises(PageError, match=r"No one has 'Q3 & deck' open; it was closed at \d\d:\d\d"):
        h.run(host.act, "main", "next", None, out["id"])


def test_page_state_without_a_page_is_the_one_looked_at_last(h, host, deck) -> None:
    first = publish(h, deck)
    other = deck.parent / "other"
    other.mkdir()
    (other / "index.html").write_text("<title>Other</title>")
    second = publish(h, other)
    now = [1000.0]
    host._clock = lambda: now[0]
    with socket(h, first["id"]) as a:
        a.receive_json()
        now[0] += 1
        with socket(h, second["id"]) as b:
            b.receive_json()
            assert host.state("main")["id"] == second["id"], "opened last"
            now[0] += 5
            a.send_json({"type": "active", "visible": True})
            _settle(h, lambda: host.state("main")["id"] == first["id"])
            with pytest.raises(PageError, match="None of your pages"):
                host.state("research")


def test_an_action_round_trip_returns_its_value_and_the_state_after(h, host, deck) -> None:
    out = publish(h, deck)
    with socket(h, out["id"]) as ws:
        ws.receive_json()
        ws.send_json({"type": "state", "state": {"slide": 3}})
        ws.send_json({"type": "actions", "list": [{"name": "next"}]})
        _settle(h, lambda: host.viewers(out["id"])[0].actions)
        call = h.client.portal.start_task_soon(host.act, "main", "next", {"by": 1})
        asked = ws.receive_json()
        assert asked["type"] == "action" and asked["name"] == "next" and asked["args"] == {"by": 1}
        ws.send_json({"type": "result", "call_id": "not-asked", "ok": True, "value": "ignored"})
        ws.send_json({"type": "state", "state": {"slide": 4}})
        ws.send_json({"type": "result", "call_id": asked["call_id"], "ok": True, "value": "moved"})
        assert call.result(timeout=5) == {"value": "moved", "state": {"slide": 4}}
        failing = h.client.portal.start_task_soon(host.act, "main", "next")
        asked = ws.receive_json()
        ws.send_json({"type": "result", "call_id": asked["call_id"], "ok": False, "error": "no more slides"})
        with pytest.raises(PageError, match="failed in the page: no more slides"):
            failing.result(timeout=5)
        with pytest.raises(PageError, match="has no action 'back'; it has next"):
            h.run(host.act, "main", "back")
        with pytest.raises(PageError, match="args are at most 16 KB"):
            h.run(host.act, "main", "next", "x" * (16 * 1024 + 1))


def test_an_action_the_page_does_not_answer_times_out(h, host, deck, monkeypatch) -> None:
    monkeypatch.setattr(pages_module, "ACTION_TIMEOUT_S", 0.2)
    out = publish(h, deck)
    with socket(h, out["id"]) as ws:
        ws.receive_json()
        ws.send_json({"type": "actions", "list": [{"name": "next"}]})
        _settle(h, lambda: host.viewers(out["id"])[0].actions)
        with pytest.raises(PageError, match="did not answer 'next' within"):
            h.run(host.act, "main", "next")
        assert ws.receive_json()["type"] == "action"
        assert not host.viewers(out["id"])[0].calls


def test_an_action_goes_only_to_the_active_viewer(h, host, deck) -> None:
    out = publish(h, deck)
    now = [1000.0]
    host._clock = lambda: now[0]
    with socket(h, out["id"]) as a, socket(h, out["id"]) as b:
        a.receive_json(), b.receive_json()
        for ws in (a, b):
            ws.send_json({"type": "actions", "list": [{"name": "next"}]})
        now[0] += 1
        a.send_json({"type": "active", "visible": True})
        _settle(h, lambda: all(v.actions for v in host.viewers(out["id"])) and host._active(out["id"]).token
                == host.viewers(out["id"])[0].token)
        call = h.client.portal.start_task_soon(host.act, "main", "next")
        asked = a.receive_json()
        a.send_json({"type": "result", "call_id": asked["call_id"], "ok": True, "value": None})
        assert call.result(timeout=5)["value"] is None


# --- Limits ---

def test_a_state_over_64_kb_is_dropped_and_said(h, host, deck) -> None:
    out = publish(h, deck)
    with socket(h, out["id"]) as ws:
        ws.receive_json()
        ws.send_json({"type": "state", "state": {"slide": 1}})
        ws.send_json({"type": "state", "state": "x" * (64 * 1024 + 1)})
        _settle(h, lambda: host.viewers(out["id"])[0].state_too_large)
        state = host.state("main")
        assert state["state"] == {"slide": 1} and "over 64 KB" in state["note"]
        ws.send_json({"type": "state", "too_large": True})  # the wrapper's own drop
        ws.send_json({"type": "state", "state": {"slide": 2}})
        _settle(h, lambda: host.state("main")["state"] == {"slide": 2})
        assert "note" not in host.state("main")


def test_too_many_frames_or_too_big_a_frame_closes_the_socket(h, host, deck) -> None:
    out = publish(h, deck)
    with socket(h, out["id"]) as ws:
        ws.receive_json()
        for _ in range(25):
            ws.send_json({"type": "active", "visible": True})
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1008
    with socket(h, out["id"]) as ws:
        ws.receive_json()
        ws.send_text(json.dumps({"type": "state", "state": "x" * (128 * 1024)}))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1008


def test_at_most_20_viewers_and_50_valid_actions(h, host, deck, monkeypatch) -> None:
    monkeypatch.setattr(pages_module, "MAX_VIEWERS", 2)
    out = publish(h, deck)
    with socket(h, out["id"]) as a, socket(h, out["id"]) as b:
        a.receive_json(), b.receive_json()
        with pytest.raises(WebSocketDenialResponse) as denied:
            with socket(h, out["id"]):
                pass
        assert denied.value.status_code == 429
    names = [{"name": f"a{i}"} for i in range(60)] + [{"name": "x" * 65}, {"name": "a/b"}, "junk", {"name": "a1"}]
    assert [a["name"] for a in pages_module._checked_actions(names)] == [f"a{i}" for i in range(50)]
    assert pages_module._checked_actions([{"name": "ok", "description": "d" * 600}])[0]["description"] == "d" * 500


# --- Agents, the voice copy and the MCP mounts ---

def test_processes_get_the_pages_server_only_where_pages_exist(h, tmp_path) -> None:
    auth = h.core.runtime.builder.harness_auth
    without = harness_of(default_features(dataclasses.replace(h.core.config, app_url=None)))
    assert "pages" not in harness_mcp_config(9400, auth, "main", "c_1", without)["mcpServers"]
    entry = harness_mcp_config(9400, auth, "main", "c_1", h.core.runtime.builder.harness)["mcpServers"]["pages"]
    assert entry["url"] == "http://127.0.0.1:9400/pages/mcp" and entry["headers"]["X-Claub-Conversation"] == "c_1"
    assert h.core.runtime.builder.pages is h.core.feature(Pages).host
    assert "/pages" in {getattr(r, "path", None) for r in h.core._build_mcp_app().routes}
    h.core.runtime.builder.harness = without
    assert "/pages" not in {getattr(r, "path", None) for r in h.core._build_mcp_app().routes}


def test_without_app_url_there_are_no_pages(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(V2Harness, "URL", None)
    harness = V2Harness(tmp_path, monkeypatch)
    try:
        assert harness.core.feature(Pages) is None and harness.core.runtime.builder.pages is None
        assert harness.client.get("/app/pages/wrapper.js", headers=harness.headers).status_code == 404
    finally:
        harness.close()


def test_a_voice_copy_is_told_the_pages_open_now(h, host, deck) -> None:
    contexts: list[str] = []
    factory = h.core.runtime.builder.process_factory

    def recording(agent, conv, **kw):
        contexts.append(kw["call_context"])
        return factory(agent, conv, **kw)

    h.core.runtime.builder.process_factory = recording
    out = publish(h, deck)
    h.core.runtime.builder.build_process("main", "c_1", voice=True)
    assert "Pages open now" not in contexts[-1]
    with socket(h, out["id"]) as ws:
        ws.receive_json()
        ws.send_json({"type": "actions", "list": [{"name": "next"}, {"name": "prev"}]})
        _settle(h, lambda: host.viewers(out["id"])[0].actions)
        h.core.runtime.builder.build_process("main", "c_1", voice=True)
        h.core.runtime.builder.build_process("research", "c_2", voice=True)
    assert "## Pages open now" in contexts[-2] and f"Q3 & deck (id {out['id']}); actions: next, prev" in contexts[-2]
    assert "page_state and page_action" in contexts[-2]
    assert "Pages open now" not in contexts[-1], "another agent's page is not listed"


def test_the_tools_act_for_the_calling_agent(h, host, deck) -> None:

    from claude_assistant.pages_server import create_pages_server

    server = create_pages_server(host, h.core.runtime.known, auth=harness_auth())
    request = harness_request("main", "c_9")

    async def calls():
        tools = {name: await server.get_tool(name) for name in ("publish_page", "page_state", "page_action")}
        published = json.loads(await tools["publish_page"].fn(path=str(deck), request=request))
        state = await tools["page_state"].fn(request=request)
        action = await tools["page_action"].fn(name="next", page=published["id"], request=request)
        refused = await tools["publish_page"].fn(path="/usr", request=request)
        return tools, published, state, action, refused

    tools, published, state, action, refused = h.run(calls)
    description = tools["publish_page"].description
    assert "claub.state" in description and "cdn.jsdelivr.net" in description and "{" in description
    assert h.store.pages.get(published["id"]).conversation == "c_9"
    assert state.startswith("Error: None of your pages is open")
    assert action.startswith("Error: No one has 'Q3 & deck' open")
    assert refused.startswith("Error: ") and "outside your folders" in refused


def _settle(h, condition, timeout: float = 3.0) -> None:
    """Wait (on the server's loop) until *condition* holds: the socket's frames are handled there."""
    async def wait():
        for _ in range(int(timeout / 0.01)):
            if condition():
                return True
            await asyncio.sleep(0.01)
        return condition()

    assert h.run(wait), "the condition never held"


def test_the_store_migration_makes_the_pages_table(h) -> None:
    columns = [r["name"] for r in h.store.db.all("PRAGMA table_info(pages)")]
    assert columns == ["id", "agent", "source", "title", "conversation", "version", "bytes", "created_at",
                       "updated_at"]
    assert re.fullmatch(r"[0-9a-f-]{36}", h.store.pages.put(
        "11111111-1111-4111-8111-111111111111", h.topic("main"), "/x", title="t", conversation="c", size=1).id)
