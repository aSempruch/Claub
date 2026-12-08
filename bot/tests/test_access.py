"""Cloudflare Access verification, the actor and the client version (protocol v2, section 3; plan task 6).

The keys are made here and served by a fake fetch: nothing reaches Cloudflare. Payloads follow
Cloudflare's documentation (identity login: ``email``; service token: ``common_name`` is the Client ID,
``sub`` is empty).
"""
from __future__ import annotations

import asyncio
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from claude_assistant.access import (
    AccessConfig, AccessVerifier, Actor, AppAuth, KeysUnavailable, TokenAuth, TooOld,
    Unauthorized, build_app_auth, client_of,
)
from claude_assistant.config import AssistantConfig

TEAM = "alan.cloudflareaccess.com"
AUD = "4714c1358e65fe4b408ad6d432a5f878f08194bdb4752441fd56faefa9b2b6f2"
PHONE = "e3674c29d2a7f6c48e25b6c1f0b5c3b4.access"


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY_A, KEY_B, STRANGER = _key(), _key(), _key()


def _jwk(private, kid: str) -> dict:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    return {**jwk, "kid": kid, "alg": "RS256", "use": "sig"}


class Certs:
    """The team's certs endpoint: the keys it serves now, and whether it answers."""

    def __init__(self, *keys) -> None:
        self.keys = list(keys)
        self.up = True
        self.calls: list[str] = []

    def __call__(self, url: str) -> dict:
        self.calls.append(url)
        if not self.up:
            raise OSError("certs unreachable")
        return {"keys": [_jwk(k, kid) for k, kid in self.keys]}


class Health:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def ok(self, subsystem: str) -> None:
        self.events.append(("ok", subsystem))

    def fail(self, subsystem: str, error: str) -> None:
        self.events.append(("fail", subsystem))


def _token(private=KEY_A, kid="k1", **claims) -> str:
    now = int(time.time())
    payload = {"aud": [AUD], "iss": f"https://{TEAM}", "iat": now, "exp": now + 3600, "type": "app", **claims}
    payload = {k: v for k, v in payload.items() if v is not None}
    return jwt.encode(payload, private, algorithm="RS256", headers={"kid": kid})


def _identity(**kw) -> str:
    return _token(email="Alan@example.com", sub="7335d417-61da-459d-899c-0a01c76a2f94", **kw)


def _service(**kw) -> str:
    return _token(common_name=PHONE, sub="", **kw)


def _verifier(certs: Certs, health=None) -> AccessVerifier:
    return AccessVerifier(TEAM, AUD, ["alan@example.com"], {PHONE: "pixel-9"}, fetch=certs, health=health)


def run(coro):
    return asyncio.run(coro)


def test_identity_token_gives_the_email_actor() -> None:
    v = _verifier(Certs((KEY_A, "k1")))
    assert run(v.verify(_identity())) == Actor("alan@web", "person")


def test_service_token_is_named_by_its_client_id() -> None:
    v = _verifier(Certs((KEY_A, "k1")))
    assert run(v.verify(_service())) == Actor("pixel-9", "device")


@pytest.mark.parametrize("token", [
    _identity(aud=["someone-elses-app"]),
    _identity(iss="https://other.cloudflareaccess.com"),
    _identity(exp=int(time.time()) - 3600),
    _token(email="mallory@example.com"),
    _token(common_name="0000.access", sub=""),
    _token(sub="x"),
    _identity(private=STRANGER),
    _identity(aud=None),
    jwt.encode({"email": "alan@example.com", "aud": AUD, "iss": f"https://{TEAM}", "exp": int(time.time()) + 60},
               "secret", algorithm="HS256", headers={"kid": "k1"}),
    jwt.encode({"email": "alan@example.com", "aud": AUD, "iss": f"https://{TEAM}", "exp": int(time.time()) + 60},
               None, algorithm="none", headers={"kid": "k1"}),
    "not a jwt",
    "",
], ids=["wrong aud", "wrong iss", "expired", "unlisted email", "unlisted service token", "no subject", "unsigned by the team",
        "no aud", "hs256", "alg none", "garbage", "missing"])
def test_wrong_aud_wrong_iss_expired_unlisted_and_unsigned_are_all_401(token: str) -> None:
    v = _verifier(Certs((KEY_A, "k1")))
    with pytest.raises(Unauthorized):
        run(v.verify(token))


def test_unknown_kid_refetches_once_and_then_fails() -> None:
    certs = Certs((KEY_A, "k1"))
    v = _verifier(certs)
    assert run(v.verify(_identity())).name == "alan@web"
    assert len(certs.calls) == 1 and certs.calls[0] == f"https://{TEAM}/cdn-cgi/access/certs"
    with pytest.raises(Unauthorized):
        run(v.verify(_identity(private=KEY_B, kid="k2")))
    assert len(certs.calls) == 2  # one refetch for the unknown kid
    with pytest.raises(KeysUnavailable):  # not another fetch within the minute: retry later, not 401
        run(v.verify(_identity(private=KEY_B, kid="k3")))
    assert len(certs.calls) == 2


def test_a_rotated_key_is_picked_up_by_its_kid() -> None:
    certs = Certs((KEY_A, "k1"))
    t = [0.0]
    v = AccessVerifier(TEAM, AUD, ["alan@example.com"], {PHONE: "pixel-9"}, fetch=certs, monotonic=lambda: t[0])
    run(v.verify(_identity()))
    certs.keys.append((KEY_B, "k2"))  # Cloudflare rotates; the old key stays valid a while
    t[0] = 120.0
    assert run(v.verify(_service(private=KEY_B, kid="k2"))).name == "pixel-9"
    assert run(v.verify(_identity())).name == "alan@web"


def test_cached_keys_survive_a_failed_fetch() -> None:
    """Review focus 4: Cloudflare unreachable must not lock out a token signed by a key already known."""
    certs, health = Certs((KEY_A, "k1")), Health()
    t = [0.0]
    v = AccessVerifier(TEAM, AUD, ["alan@example.com"], {PHONE: "pixel-9"}, fetch=certs, health=health,
                       monotonic=lambda: t[0])
    run(v.verify(_identity()))
    certs.up = False
    t[0] = 600.0
    assert run(v.refresh()) is False
    assert run(v.verify(_identity())).name == "alan@web"
    with pytest.raises(KeysUnavailable) as later:  # a rotated key while Cloudflare is down: retry, not 401
        run(v.verify(_identity(private=KEY_B, kid="k2")))
    assert later.value.retry_after_s >= 1
    assert ("fail", "access") in health.events


def test_a_failing_key_fetch_is_a_health_failure_not_a_401_storm() -> None:
    """Review focus 4: with no key known and the certs unreachable, a request is 503 (KeysUnavailable), the
    subsystem ``access`` fails, and the certs are not fetched again for every request."""
    certs, health = Certs((KEY_A, "k1")), Health()
    certs.up = False
    v = _verifier(certs, health)
    for _ in range(5):
        with pytest.raises(KeysUnavailable):
            run(v.verify(_identity()))
    assert len(certs.calls) == 1
    assert health.events == [("fail", "access")]


def test_token_auth_and_the_modes() -> None:
    token = TokenAuth("dev-token")
    assert token.verify("Bearer dev-token") == Actor("dev", "dev")
    with pytest.raises(Unauthorized):
        token.verify("Bearer other")
    v = _verifier(Certs((KEY_A, "k1")))
    only_access = AppAuth("access", verifier=v)
    with pytest.raises(Unauthorized):
        run(only_access.actor({"authorization": "Bearer dev-token"}))
    assert run(only_access.actor({"cf-access-jwt-assertion": _service()})).name == "pixel-9"
    with pytest.raises(Unauthorized):
        run(AppAuth("access").actor({"cf-access-jwt-assertion": _service()}))  # no app.access: nothing passes
    assert run(AppAuth("token", token=token).actor({"authorization": "Bearer dev-token"})).name == "dev"
    with pytest.raises(ValueError):
        AppAuth("access+token", verifier=v, token=token)  # the bearer fallback is gone
    with pytest.raises(ValueError):
        AppAuth("token")


def test_an_instance_authenticates_with_access_only() -> None:
    assert build_app_auth(AssistantConfig(app_enabled=True)).mode == "access"
    access = AssistantConfig(app_enabled=True, app_access=AccessConfig(TEAM, AUD, ("alan@example.com",), {}))
    built = build_app_auth(access)
    assert built.mode == "access" and built.token is None and built.verifier.issuer == f"https://{TEAM}"


def test_the_client_version() -> None:
    mins = {"android": 12, "conformance": 1}
    assert client_of({}, mins) is None
    assert client_of({"x-claub-client": "android/14"}, mins).build == "14"
    assert client_of({"x-claub-client": "web/2026.11.20"}, mins).name == "web"
    with pytest.raises(TooOld) as old:
        client_of({"x-claub-client": "android/11"}, mins)
    assert old.value.minimum == "android/12"
    assert client_of({"x-claub-client": "conformance/beta"}, mins).build == "beta"  # not a number: served
    assert client_of({"x-claub-client": "android/2026.11.20"}, mins).build == "2026.11.20"


def test_a_valid_token_is_never_401_because_a_refetch_was_spent() -> None:
    """Review M2: a made-up kid spends the minute's refetch, Cloudflare rotates, and Alan's token with the new kid
    is 503 with a retry hint (not 401) until the next fetch, which then accepts it."""
    certs = Certs((KEY_A, "k1"))
    t = [0.0]
    v = AccessVerifier(TEAM, AUD, ["alan@example.com"], {PHONE: "pixel-9"}, fetch=certs, monotonic=lambda: t[0])
    run(v.verify(_identity()))
    t[0] = 100.0
    with pytest.raises(Unauthorized):  # its fetch just succeeded without that key: really not Cloudflare's
        run(v.verify(_identity(private=STRANGER, kid="made-up")))
    certs.keys.append((KEY_B, "k2"))
    t[0] = 130.0
    with pytest.raises(KeysUnavailable) as retry:
        run(v.verify(_identity(private=KEY_B, kid="k2")))
    assert retry.value.retry_after_s == 30
    t[0] = 161.0
    assert run(v.verify(_identity(private=KEY_B, kid="k2"))).name == "alan@web"


def test_the_periodic_refresh_drops_a_retired_key() -> None:
    certs = Certs((KEY_A, "k1"))
    v = _verifier(certs)
    run(v.verify(_identity()))
    certs.keys = [(KEY_B, "k2")]  # Cloudflare retired k1

    async def one_round() -> None:
        task = asyncio.create_task(v.refresh_forever(0.01))
        await asyncio.sleep(0.05)
        task.cancel()

    run(one_round())
    with pytest.raises((Unauthorized, KeysUnavailable)):
        run(v.verify(_identity()))
    assert run(v.verify(_identity(private=KEY_B, kid="k2"))).name == "alan@web"


def test_local_auth_accepts_a_request_as_the_local_person() -> None:
    """``app.auth: local`` (a loopback bind only): every request is the one local person, with no header."""
    local = AppAuth("local")
    assert run(local.actor({"host": "127.0.0.1:9420"})) == Actor("local", "person")
    assert run(local.actor({"host": "localhost:9420", "cf-access-jwt-assertion": "junk"})) == Actor("local", "person")
    config = AssistantConfig(app_enabled=True, app_auth="local", app_bind="127.0.0.1")
    assert build_app_auth(config).mode == "local"


def test_local_auth_refuses_a_foreign_host() -> None:
    """DNS rebinding: a page on another name that resolves to 127.0.0.1 sends no Origin on a same-origin GET, but
    its Host is that name. Local mode serves only the loopback names and app.url's host, on any port."""
    from claude_assistant.access import ForeignHost
    config = AssistantConfig(app_enabled=True, app_auth="local", app_bind="127.0.0.1", app_url="http://claub.box:9420")
    local = build_app_auth(config)
    for host in ("127.0.0.1:9420", "localhost:9420", "[::1]:9420", "LOCALHOST", "claub.box:9420", "127.0.0.1"):
        assert run(local.actor({"host": host})) == Actor("local", "person"), host
    for host in ("evil.example:9420", "evil.example", "", "127.0.0.1.evil.example", "[::2]:9420"):
        with pytest.raises(ForeignHost):
            run(local.actor({"host": host}))
    with pytest.raises(ForeignHost):
        run(local.actor({}))
