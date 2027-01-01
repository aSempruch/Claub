"""Who is calling app protocol v2: the signed header of the login in front of it (Cloudflare Access or
Authentik, whichever ``app.access`` describes), or the test bearer (spec section 3).

Cloudflare Access in front of the hostname authenticates the caller (Alan's
browser login, a device's service token) and forwards the application token
as ``Cf-Access-Jwt-Assertion``. ``AccessVerifier`` checks its signature
against the team's published keys, ``aud`` (the application's audience tag),
``iss`` (the team domain), ``exp``, and that its subject is allowed:

- an identity login names an ``email``; allowed when it is in
  ``app.access.emails``, and the actor is ``<local part>@web``;
- a service token's payload is ``{type: "app", common_name: "<Client ID>",
  sub: ""}``; allowed when ``app.access.service_tokens`` maps that Client ID
  (``….access``) to a device name, which is the actor (the token's display
  name is not in the JWT; plan step 4, "Cloudflare Access").

Keys (``https://<team domain>/cdn-cgi/access/certs``) are cached by ``kid``;
an unknown ``kid`` refetches them (at most once a minute, so a forged one
cannot make every request fetch), and they are fetched hourly besides, so
a key Cloudflare retires stops being trusted. A failed fetch keeps serving
the cached keys and is a health failure (subsystem ``access``). A token
is refused (401) only when a fetch made for it just succeeded without its
key; when the fetch was not due yet or failed, verification is
``KeysUnavailable`` (503 with a retry hint), so a client never signs out
because Cloudflare could not be reached or a key was just rotated.

Authentik's proxy (an outpost the reverse proxy asks about each request, "forward auth") hands over its token as
``X-Authentik-Jwt``. ``AuthentikVerifier`` checks it the same way, but with a shared secret: a proxy provider
always signs HS256 with its own client secret, which each instance holds for its own provider only. A person is
known by ``email`` (``app.access.emails``); a device signs in with a service account's app password, has no
email, and is known by ``preferred_username`` (``app.access.service_accounts``).

``TokenAuth`` is a fixed bearer, actor ``dev``, for the conformance server
(``AppAuth`` mode ``token``).

``client_of`` reads ``X-Claub-Client: <name>/<build>`` and refuses a numeric
build below ``app.min_clients`` for its name (``426 client_too_old``); any
other build is served.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
import urllib.request
from urllib.parse import urlparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import jwt

log = logging.getLogger(__name__)

# The header Cloudflare Access adds to every authenticated request (and WebSocket upgrade) it forwards.
ACCESS_HEADER = "cf-access-jwt-assertion"
# The header Authentik's outpost answers with, which the reverse proxy copies onto the request.
AUTHENTIK_HEADER = "x-authentik-jwt"
CLIENT_HEADER = "x-claub-client"
# Access signs with RS256.
ALGORITHMS = ("RS256",)
# Clock skew allowed on exp, iat and nbf.
LEEWAY_S = 30
# Least time between two key fetches caused by unknown kids.
REFETCH_S = 60.0
# How often the keys are fetched anyway, so a retired key stops being trusted.
REFRESH_S = 3600.0
FETCH_TIMEOUT_S = 10.0
HEALTH = "access"


class Unauthorized(Exception):
    """No valid credential: 401 ``unauthorized``. The message is for the log, never for the caller."""


class ForeignHost(Unauthorized):
    """``app.auth: local`` and a ``Host`` that is not this machine's: 403 ``forbidden_host`` (DNS rebinding)."""


class KeysUnavailable(Exception):
    """The token's key is not known and could not be fetched just now: 503 ``unavailable``, retry after
    ``retry_after_s``. Never 401: a client that gets 401 signs out."""

    def __init__(self, message: str, retry_after_s: int = 0) -> None:
        super().__init__(message)
        self.retry_after_s = max(1, int(retry_after_s))


@dataclass(frozen=True)
class Actor:
    name: str  # written into the topic log and shown in the device list
    kind: str  # person | device | dev
    embed: str | None = None  # the one embed an embedding app's own login is for (``app_v2/embed_access.py``)


# A device in ``app.access``: its name, or ``{device: <name>, embed: <embed>}`` for an embedding app's own login.
Device = str | Mapping[str, str]


@dataclass(frozen=True)
class AccessConfig:
    """``app.access`` in the instance's claub.yaml."""

    team_domain: str  # e.g. alan.cloudflareaccess.com
    aud: str  # the Access application's audience tag
    emails: tuple[str, ...] = ()
    service_tokens: Mapping[str, Device] = field(default_factory=dict)  # by Client ID


@dataclass(frozen=True)
class AuthentikConfig:
    """``app.access`` with ``issuer``: an Authentik proxy provider in front of the app."""

    issuer: str  # https://<authentik>/application/o/<application slug>/
    aud: str  # the provider's client ID
    secret: str  # ``${VAR}``: where the provider's client secret is, never the secret itself
    emails: tuple[str, ...] = ()
    service_accounts: Mapping[str, Device] = field(default_factory=dict)  # by username


def _fetch_url(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Claub", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_S) as response:  # noqa: S310 (an https URL from config)
        return json.loads(response.read())


class AccessVerifier:
    """Verifies ``Cf-Access-Jwt-Assertion`` tokens for one Access application (see the module docstring)."""

    header = ACCESS_HEADER

    def __init__(
        self, team_domain: str, aud: str, emails: tuple[str, ...] | list[str] = (),
        service_tokens: Mapping[str, Device] | None = None, *, fetch: Callable[[str], dict] | None = None,
        health: Any = None, clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        domain = team_domain.strip().removeprefix("https://").rstrip("/")
        if not domain or not aud:
            raise ValueError("app.access needs team_domain and aud")
        self.issuer = f"https://{domain}"
        self.certs_url = f"{self.issuer}/cdn-cgi/access/certs"
        self.aud = aud
        self.emails = {e.strip().lower() for e in emails}
        self.service_tokens = dict(service_tokens or {})
        self._fetch = fetch or _fetch_url
        self._health = health
        self._clock = clock
        self._monotonic = monotonic
        self._keys: dict[str, Any] = {}
        # When the keys were last fetched, and when an unknown kid last made them be fetched again.
        self._fetched_at: float | None = None
        self._unknown_at: float | None = None
        self._lock = asyncio.Lock()

    @classmethod
    def from_config(cls, config: AccessConfig, **kwargs: Any) -> AccessVerifier:
        return cls(config.team_domain, config.aud, config.emails, config.service_tokens, **kwargs)

    # --- Keys ---

    def _report(self, ok: bool, error: str = "") -> None:
        if self._health is None:
            return
        if ok:
            self._health.ok(HEALTH)
        else:
            self._health.fail(HEALTH, error)

    async def refresh(self) -> bool:
        """Fetch the team's keys; whether that worked. A failure keeps the cached keys."""
        async with self._lock:
            return await self._refresh()

    async def _refresh(self) -> bool:
        self._fetched_at = self._monotonic()
        try:
            document = await asyncio.to_thread(self._fetch, self.certs_url)
            keys = {}
            for k in jwt.PyJWKSet.from_dict(document).keys:
                if k.key_id:
                    keys[k.key_id] = k
            if not keys:
                raise ValueError("no keys with a kid")
        except Exception as exc:  # noqa: BLE001 (any failure to fetch or parse is the same failure)
            log.warning("Could not fetch the Cloudflare Access keys from %s: %s", self.certs_url, exc)
            self._report(False, f"could not fetch the Cloudflare Access keys ({self.certs_url}): {type(exc).__name__}: {exc}")
            return False
        self._keys = keys
        self._report(True)
        return True

    async def refresh_forever(self, interval_s: float = REFRESH_S) -> None:
        """Fetch the keys every *interval_s*, so a key Cloudflare retires stops being trusted without a restart.

        A failed fetch keeps the cached keys (and is a health failure).
        """
        while True:
            await asyncio.sleep(interval_s)
            await self.refresh()

    async def _key(self, kid: str) -> Any:
        """The key named *kid*. ``Unauthorized`` only when a fetch made for this token just succeeded and lacks
        it; when a fetch was not allowed yet (at most one a minute) or failed, ``KeysUnavailable`` (retry)."""
        if kid in self._keys:
            return self._keys[kid]
        async with self._lock:
            if kid in self._keys:
                return self._keys[kid]
            last = self._unknown_at if self._keys else self._fetched_at
            wait = 0.0 if last is None else REFETCH_S - (self._monotonic() - last)
            if wait > 0:
                raise KeysUnavailable(f"key id {kid!r} is not known yet; the keys are fetched again soon", wait)
            if self._keys:
                self._unknown_at = self._monotonic()
            fetched = await self._refresh()
            if kid in self._keys:
                return self._keys[kid]
            if not fetched:
                raise KeysUnavailable("the Cloudflare Access keys could not be fetched", REFETCH_S)
            raise Unauthorized(f"unknown key id {kid!r}")

    # --- Tokens ---

    async def verify(self, token: str) -> Actor:
        """The actor *token* names; ``Unauthorized`` for anything else, ``KeysUnavailable`` without keys."""
        if not token:
            raise Unauthorized("no Cf-Access-Jwt-Assertion")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise Unauthorized(f"not a JWT: {exc}") from None
        if header.get("alg") not in ALGORITHMS:
            raise Unauthorized(f"algorithm {header.get('alg')!r} is not accepted")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise Unauthorized("the token names no key")
        key = await self._key(kid)
        try:
            claims = jwt.decode(
                token, key.key, algorithms=list(ALGORITHMS), audience=self.aud, issuer=self.issuer,
                leeway=LEEWAY_S, options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise Unauthorized(f"rejected: {type(exc).__name__}: {exc}") from None
        return self.actor(claims)

    def actor(self, claims: Mapping[str, Any]) -> Actor:
        email = claims.get("email")
        if isinstance(email, str) and email:
            return _person(email, self.emails)
        common_name = claims.get("common_name")
        if isinstance(common_name, str) and common_name:
            device = self.service_tokens.get(common_name)
            if device is None:
                raise Unauthorized(f"service token {common_name} is not in app.access.service_tokens")
            return _device(device)
        raise Unauthorized("the token names neither an email nor a service token")


def _person(email: str, allowed: set[str]) -> Actor:
    if email.lower() not in allowed:
        raise Unauthorized(f"{email} is not in app.access.emails")
    return Actor(f"{email.split('@', 1)[0].lower()}@web", "person")


def _device(device: Device) -> Actor:
    return Actor(device, "device") if isinstance(device, str) else Actor(device["device"], "device", device["embed"])


class AuthentikVerifier:
    """Verifies ``X-Authentik-Jwt`` tokens of one Authentik proxy provider (see the module docstring)."""

    header = AUTHENTIK_HEADER
    # Authentik makes client secrets of 128 characters; anything this short is a mistake, and guessable.
    MIN_SECRET = 32

    def __init__(self, issuer: str, aud: str, secret: str, emails: tuple[str, ...] | list[str] = (),
                 service_accounts: Mapping[str, Device] | None = None) -> None:
        if not issuer or not aud:
            raise ValueError("app.access needs issuer and aud")
        if len(secret) < self.MIN_SECRET:
            raise ValueError("app.access.secret: its environment variable is unset or too short")
        self.issuer = issuer
        self.aud = aud
        self._secret = secret
        self.emails = {e.strip().lower() for e in emails}
        self.service_accounts = dict(service_accounts or {})

    @classmethod
    def from_config(cls, config: AuthentikConfig) -> AuthentikVerifier:
        secret = os.environ.get(config.secret.removeprefix("${").removesuffix("}"), "").strip()
        return cls(config.issuer, config.aud, secret, config.emails, config.service_accounts)

    async def verify(self, token: str) -> Actor:
        """The actor *token* names; ``Unauthorized`` for anything else."""
        if not token:
            raise Unauthorized("no X-Authentik-Jwt")
        try:
            claims = jwt.decode(
                token, self._secret, algorithms=["HS256"], audience=self.aud, issuer=self.issuer, leeway=LEEWAY_S,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise Unauthorized(f"rejected: {type(exc).__name__}: {exc}") from None
        email = claims.get("email")
        if isinstance(email, str) and email:
            return _person(email, self.emails)
        username = claims.get("preferred_username")
        device = self.service_accounts.get(username) if isinstance(username, str) else None
        if device is None:
            raise Unauthorized(f"service account {username!r} is not in app.access.service_accounts")
        return _device(device)


class TokenAuth:
    """A fixed bearer token, actor ``dev`` (the conformance server)."""

    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError("token auth needs a token")
        self._expected = f"Bearer {token}".encode()

    def matches(self, authorization: str) -> bool:
        return hmac.compare_digest(authorization.encode(), self._expected)

    def verify(self, authorization: str) -> Actor:
        if not self.matches(authorization):
            raise Unauthorized("missing or wrong bearer token")
        return Actor("dev", "dev")


AUTH_MODES = ("access", "token", "local")
# ``local``'s one caller: the person at the machine (the app is reachable on loopback only).
LOCAL_ACTOR = Actor("local", "person")
# The names ``local`` answers to, besides ``app.url``'s host: a browser on the machine, or through ``ssh -L``.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def host_name(host: str) -> str:
    """A ``Host`` header's name without its port, lower case (``[::1]:9420`` is ``::1``)."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else ""
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


class AppAuth:
    """How the app protocol authenticates a request.

    - ``access`` (every instance): the header of the login in front
      (``verifier.header``), verified; nothing else. Without a verifier
      (no ``app.access``) it refuses every request.
    - ``token``: the bearer token only (actor ``dev``), for the conformance
      server, which builds it itself; no instance config selects it.
    - ``local`` (``app.auth: local``, allowed only with a loopback
      ``app.bind``): every request is ``LOCAL_ACTOR``, if its ``Host`` is a
      loopback name or ``app.url``'s host (``ForeignHost`` otherwise). The
      Origin check (``app.url``) still applies.
    """

    def __init__(self, mode: str = "access", *, verifier: AccessVerifier | AuthentikVerifier | None = None,
                 token: TokenAuth | None = None, hosts: frozenset[str] = LOOPBACK_HOSTS) -> None:
        if mode not in AUTH_MODES:
            raise ValueError(f"auth mode must be one of {', '.join(AUTH_MODES)}, got {mode!r}")
        if mode == "token" and token is None:
            raise ValueError("token auth needs a token")
        self.mode, self.verifier, self.token = mode, verifier, token
        # ``local``: the Host names served (any port). A page on another name that resolves to 127.0.0.1 (DNS
        # rebinding) sends no Origin on a same-origin request, but its Host is that name.
        self.hosts = frozenset(hosts)

    async def actor(self, headers: Mapping[str, str]) -> Actor:
        """The verified caller of a request with *headers* (lower-case names, as Starlette gives them)."""
        if self.mode == "token":
            return self.token.verify(headers.get("authorization", ""))
        if self.mode == "local":
            if host_name(headers.get("host", "")) not in self.hosts:
                raise ForeignHost(f"Host {headers.get('host', '')[:200]!r} is not this machine's")
            return LOCAL_ACTOR
        if self.verifier is None:
            raise Unauthorized("app.access is not configured: protocol v2 refuses every request")
        return await self.verifier.verify(headers.get(self.verifier.header, ""))


def build_app_auth(config: Any, *, health: Any = None, fetch: Callable[[str], dict] | None = None) -> AppAuth:
    """The ``AppAuth`` of an instance's config: the local person (``app.auth: local``), else the login
    ``app.access`` describes."""
    if getattr(config, "app_auth", "access") == "local":
        own = urlparse(config.app_url).hostname if getattr(config, "app_url", None) else None
        return AppAuth("local", hosts=LOOPBACK_HOSTS | ({own.lower()} if own else set()))
    access = getattr(config, "app_access", None)
    if isinstance(access, AuthentikConfig):
        return AppAuth("access", verifier=AuthentikVerifier.from_config(access))
    verifier = AccessVerifier.from_config(access, health=health, fetch=fetch) if access is not None else None
    return AppAuth("access", verifier=verifier)


@dataclass(frozen=True)
class Client:
    name: str
    build: str


class TooOld(Exception):
    """The client's build is below the oldest served: 426 ``client_too_old`` with ``details.min``."""

    def __init__(self, client: Client, minimum: str) -> None:
        super().__init__(f"{client.name} {client.build} is too old; update to {minimum} or later")
        self.client, self.minimum = client, minimum


def client_of(headers: Mapping[str, str], min_clients: Mapping[str, int] | None = None) -> Client | None:
    """The ``X-Claub-Client`` of a request (None without one: served); ``TooOld`` below ``app.min_clients``."""
    raw = headers.get(CLIENT_HEADER, "")
    if "/" not in raw:
        return None
    name, _, build = raw.partition("/")
    client = Client(name.strip(), build.strip())
    floor = (min_clients or {}).get(client.name)
    # Only a numeric build of a name with a minimum is compared; any other build (web/2026.11.20) is served.
    if floor is not None and client.build.isdigit() and int(client.build) < floor:
        raise TooOld(client, f"{client.name}/{floor}")
    return client
