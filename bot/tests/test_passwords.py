"""The agents' password manager (``passwords``): what it keeps, who gets it, and that no tool shows a password."""
from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import httpx
import pytest

from claude_assistant import passwords
from claude_assistant.backup import run_backup
from claude_assistant.embedded_mcp import combine_mcp_apps, secret_endpoint
from claude_assistant.passwords import PasswordError, Passwords, generate, main, site_of
from claude_assistant.passwords_server import create_passwords_server
from tests.fakes import harness_auth


@pytest.fixture
def book(tmp_path) -> Passwords:
    return Passwords(tmp_path / passwords.DB_NAME)


def _value(book: Passwords, label: str, agent: str = "career") -> str:
    return book.take(agent, label)["value"]


@pytest.mark.parametrize("given,host", [
    ("https://acme.wd5.Example.com/en-US/login?x=1", "acme.wd5.example.com"), ("www.example.com", "example.com"),
    ("example.com:8443/a", "example.com"), ("user@example.com", "example.com")])
def test_a_site_is_its_host(given, host) -> None:
    assert site_of(given) == host


@pytest.mark.parametrize("given", ["", "com", "localhost", "exa mple.com", "https://", ".example.com", "http://[::1"])
def test_what_is_not_a_site_is_refused(given) -> None:
    with pytest.raises(PasswordError):
        site_of(given)


def test_a_generated_password_has_every_kind_and_its_length() -> None:
    for length in (8, 20, 64):
        value = generate(length)
        assert len(value) == length and value[0].isalpha()
        assert any(c.islower() for c in value) and any(c.isupper() for c in value)
        assert any(c.isdigit() for c in value) and any(c in passwords.SYMBOLS for c in value)
    assert generate(12, symbols=False).isalnum()
    assert generate() != generate()
    for length in (7, 65, True, "20"):
        with pytest.raises(PasswordError):
            generate(length)


def test_a_login_is_kept_privately_and_typed_by_its_label(book) -> None:
    card = book.create("career", "https://acme.example.com/signup", "me@example.com")
    assert card["login"] == "acme.example.com" and card["type_with_label"] == "saved:acme.example.com"
    assert stat.S_IMODE(book.path.stat().st_mode) == 0o600
    taken = book.take("career", card["type_with_label"])
    assert taken["status"] == "provided" and taken["sites"] == ["acme.example.com"] and len(taken["value"]) == passwords.DEFAULT_LENGTH
    assert taken["value"] not in json.dumps(card) + json.dumps(book.list("career"))
    assert Passwords(book.path).take("career", "saved:acme.example.com")["value"] == taken["value"], "after a restart"
    assert book.list("career")[0]["last_used"]


def test_one_login_per_site_and_username(book) -> None:
    book.create("career", "acme.example.com", "me@example.com")
    with pytest.raises(PasswordError, match="already have"):
        book.create("career", "https://acme.example.com/x", "ME@example.com")
    assert book.create("career", "acme.example.com", "other@example.com")["login"] == "acme.example.com-2"


def test_an_agent_has_only_its_own_logins(book) -> None:
    book.create("career", "acme.example.com", "me@example.com")
    assert book.list("main") == []
    for act in (lambda: book.take("main", "saved:acme.example.com"), lambda: book.change("main", "acme.example.com"),
                lambda: book.delete("main", "acme.example.com")):
        with pytest.raises(PasswordError, match="no saved login"):
            act()


def test_a_changed_password_keeps_the_one_before_and_can_be_undone(book) -> None:
    name = book.create("career", "acme.example.com", "me@example.com")["login"]
    first = _value(book, f"saved:{name}")
    for act in (lambda: _value(book, f"saved:{name}:previous"), lambda: book.change("career", name, undo=True)):
        with pytest.raises(PasswordError, match="no previous"):
            act()
    book.change("career", name)
    second = _value(book, f"saved:{name}")
    assert second != first and _value(book, f"saved:{name}:previous") == first
    book.change("career", name, undo=True)
    assert _value(book, f"saved:{name}") == first and _value(book, f"saved:{name}:previous") == second
    for _ in range(9):
        book.change("career", name)
    [(_, kept)] = book.reveal(name)
    assert len(kept) == passwords.KEEP


def test_a_login_is_corrected_and_deleted(book) -> None:
    name = book.create("career", "acme.example.com", "me@example.com")["login"]
    card = book.update("career", name, username="you@example.com", add_site="https://login.example.org/x")
    assert card["username"] == "you@example.com" and card["sites"] == ["acme.example.com", "login.example.org"]
    book.delete("career", name)
    assert book.list("career") == []


def test_the_backup_has_the_logins_as_private_as_they_were(book, tmp_path) -> None:
    from datetime import datetime
    book.create("career", "acme.example.com", "me@example.com")
    backups = tmp_path / "backups"
    backups.mkdir()
    copy = run_backup(tmp_path, backups, now=datetime.now().astimezone()).path / passwords.DB_NAME
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert _value(Passwords(copy), "saved:acme.example.com") == _value(book, "saved:acme.example.com")


def test_the_user_reads_a_password_on_the_host(book, tmp_path, capsys) -> None:
    assert main([str(tmp_path), "list"]) == 0 and not book.path.exists(), "reading makes no database"
    book.create("career", "acme.example.com", "me@example.com")
    value = _value(book, "saved:acme.example.com")
    capsys.readouterr()
    assert main([str(tmp_path), "list"]) == 0
    listed = capsys.readouterr().out
    assert "acme.example.com" in listed and value not in listed
    assert main([str(tmp_path), "show", "acme.example.com"]) == 0
    assert value in capsys.readouterr().out
    assert main([str(tmp_path), "show", "acme.example.com", "--agent", "main"]) == 1


# --- Through the embedded server ---

@pytest.mark.asyncio
async def test_the_secret_endpoint_answers_saved_labels_without_the_app(book, caplog) -> None:
    caplog.set_level("DEBUG")
    auth = harness_auth()
    book.create("career", "acme.example.com", "me@example.com")
    app = combine_mcp_apps([], auth=auth, secret=secret_endpoint(
        auth, lambda conv: {"c_1": "career", "c_2": "main"}.get(conv), lambda: None, book))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        async def ask(conv: str, agent: str, label: str) -> httpx.Response:
            return await client.post(f"/secret/{conv}", json={"label": label},
                                     headers={"Authorization": f"Bearer {auth.token(agent, conv)}"})
        given = await ask("c_1", "career", "saved:acme.example.com")
        assert given.status_code == 200
        assert given.json() == book.take("career", "saved:acme.example.com")
        assert (await ask("c_1", "main", "saved:acme.example.com")).status_code == 401
        other = await ask("c_2", "main", "saved:acme.example.com")
        assert other.status_code == 404 and other.json()["status"] == "unavailable" and "value" not in other.json()
        assert (await ask("c_1", "career", "My bank password")).status_code == 503, "no app to ask the user in"
    assert given.json()["value"] not in caplog.text


@pytest.mark.asyncio
async def test_no_tool_shows_a_password(book) -> None:
    auth = harness_auth()
    server = create_passwords_server(book, {"career"}, auth=auth)
    request = SimpleNamespace(headers={k.lower(): v for k, v in auth.headers("career", "c_1").items()})

    async def call(name: str, **args) -> str:
        return await (await server.get_tool(name)).fn(request=request, **args)

    said = [await call("create_login", site="acme.example.com", username="me@example.com"),
            await call("list_logins"),
            await call("change_password", login="acme.example.com"),
            await call("update_login", login="acme.example.com", add_site="example.org"),
            await call("list_logins")]
    [(_, kept)] = book.reveal("acme.example.com")
    assert (await call("delete_login", login="nope")).startswith("Error: ")
    said.append(await call("delete_login", login="acme.example.com"))
    assert len(kept) == 2 and not any(value in text for value in kept for text in said)
    assert not any(text.startswith("Error") for text in said), said
    request.headers["authorization"] = "Bearer wrong"
    assert (await call("list_logins")).startswith("Error: ")
