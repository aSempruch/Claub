"""Authentik's proxy in front of the app (``app.access`` with ``issuer``): the outpost's ``X-Authentik-Jwt``, which it
signs HS256 with the provider's client secret (a proxy provider takes no signing key). Payloads are the shape a
real outpost (2026.11) sent for a person and for a service account."""
from __future__ import annotations

import asyncio
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from claude_assistant.access import (
    AccessConfig, Actor, AppAuth, AuthentikConfig, AuthentikVerifier, Unauthorized, build_app_auth,
)
from claude_assistant.config import AssistantConfig, load_config
from tests.test_claub_config import compile_source

ISSUER = "https://auth.example.com/application/o/claub/"
AUD = "8bonERtrpdIeZ1aTpjOHL7PKUwnxqS4sZRAWitsy"
SECRET = "s" * 128


def _token(secret=SECRET, algorithm="HS256", **claims) -> str:
    now = int(time.time())
    payload = {"aud": AUD, "iss": ISSUER, "iat": now, "exp": now + 3600, "sub": "aee1", "email": "", **claims}
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, secret, algorithm=algorithm)


def _person(**kw) -> str:
    return _token(**{"email": "Alan@example.com", "preferred_username": "alan", **kw})


def _device(**kw) -> str:
    return _token(**{"preferred_username": "claub-phone", **kw})


def _verifier() -> AuthentikVerifier:
    return AuthentikVerifier(ISSUER, AUD, SECRET, ["alan@example.com"], {"claub-phone": "android"})


def run(coro):
    return asyncio.run(coro)


def test_a_person_is_known_by_email_and_a_device_by_its_service_account() -> None:
    assert run(_verifier().verify(_person())) == Actor("alan@web", "person")
    assert run(_verifier().verify(_device())) == Actor("android", "device")


@pytest.mark.parametrize("token", [
    _person(aud="another-app"), _person(aud=None), _person(iss="https://auth.example.com/application/o/other/"),
    _person(iss=None), _person(exp=int(time.time()) - 3600), _person(exp=None), _person(secret="x" * 128),
    _person(algorithm="HS512"), _person(secret=None, algorithm="none"),
    _token(secret=rsa.generate_private_key(public_exponent=65537, key_size=2048), algorithm="RS256",
           email="alan@example.com"),
    _person(email="mallory@example.com"), _device(preferred_username="mallory"), _token(),
    # A person whose username is a device's name is still a person, and not a listed one.
    _person(email="mallory@example.com", preferred_username="claub-phone"),
    "not a jwt", "",
], ids=["wrong aud", "no aud", "wrong iss", "no iss", "expired", "no exp", "wrong secret", "hs512", "alg none", "rs256",
        "unlisted email", "unlisted account", "nobody", "person named as a device", "garbage", "missing"])
def test_anything_else_is_refused(token: str) -> None:
    with pytest.raises(Unauthorized):
        run(_verifier().verify(token))


def test_only_its_own_header_counts() -> None:
    auth = AppAuth("access", verifier=_verifier())
    assert run(auth.actor({"x-authentik-jwt": _person()})).name == "alan@web"
    for headers in ({}, {"cf-access-jwt-assertion": _person()}, {"x-authentik-email": "alan@example.com"},
                    {"authorization": f"Bearer {_person()}"}):
        with pytest.raises(Unauthorized):
            run(auth.actor(headers))


def test_the_secret_comes_from_the_environment(monkeypatch) -> None:
    config = AssistantConfig(app_enabled=True, app_access=AuthentikConfig(
        ISSUER, AUD, "${CLAUB_ACCESS_SECRET}", ("alan@example.com",), {"claub-phone": "android"}))
    for unset in (None, "", "short"):
        monkeypatch.delenv("CLAUB_ACCESS_SECRET", raising=False)
        if unset is not None:
            monkeypatch.setenv("CLAUB_ACCESS_SECRET", unset)
        with pytest.raises(ValueError, match="app.access.secret"):
            build_app_auth(config)
    monkeypatch.setenv("CLAUB_ACCESS_SECRET", SECRET)
    assert run(build_app_auth(config).actor({"x-authentik-jwt": _device()})).name == "android"
    assert SECRET not in repr(config.app_access) + repr(build_app_auth(config).verifier)


def _load(tmp_path, access):
    (home := tmp_path / str(len(list(tmp_path.iterdir())))).mkdir()
    return load_config(compile_source(home, {"app": {"access": access}})).app_access


GOOD = {"issuer": ISSUER, "aud": AUD, "secret": "${CLAUB_ACCESS_SECRET}", "emails": ["alan@example.com"],
        "service_accounts": {"claub-phone": "android"}}


def test_the_config_names_either_authentik_or_cloudflare(tmp_path) -> None:
    assert _load(tmp_path, GOOD) == AuthentikConfig(ISSUER, AUD, "${CLAUB_ACCESS_SECRET}", ("alan@example.com",),
                                                    {"claub-phone": "android"})
    assert isinstance(_load(tmp_path, {"team_domain": "t.cloudflareaccess.com", "aud": "a"}), AccessConfig)


@pytest.mark.parametrize(("change", "match"), [
    ({"secret": SECRET}, "app.access.secret"), ({"secret": None}, "app.access.secret"),
    ({"issuer": "http://auth.example.com/"}, "app.access.issuer"), ({"team_domain": "t"}, "team_domain"),
    ({"service_tokens": {}}, "service_tokens"), ({"aud": None}, "app.access.aud"),
], ids=["secret in the file", "no secret", "http issuer", "both", "the other's devices", "no aud"])
def test_a_bad_config_is_refused(tmp_path, change, match) -> None:
    access = {k: v for k, v in {**GOOD, **change}.items() if v is not None}
    with pytest.raises(ValueError, match=match):
        _load(tmp_path, access)
