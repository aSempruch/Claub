"""Web Push to a browser: the instance's VAPID key, and the sender (RFC 8030, 8291, 8292).

A browser that turned notifications on gave the web app a subscription: an
endpoint at its vendor's push service and two keys. A push is the payload
encrypted for those keys (``aes128gcm``, by ``http_ece``), POSTed to the
endpoint with a VAPID header: a short-lived ES256 token signed with this
instance's key, whose public half the browser subscribed with
(``GET /app/v2/push/webpush-key``).

The key is made at the first start of an app-enabled instance and kept in
``data/webpush/vapid-private.pem`` (mode 600): not in the repository, the
database or its backups, and never logged. Losing it only makes each
browser subscribe again, which the web app does when it sees another key.

``WebPushSender.send`` has ``FcmSender``'s interface and result words; its
*target* is the device's stored subscription JSON. Nothing blocks the loop.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import http_ece
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from claude_assistant.health import Health
from claude_assistant.key_files import load_or_create_p256
from claude_assistant.push import ERROR, OK, UNREGISTERED

log = logging.getLogger(__name__)

KEY_DIR = "webpush"
KEY_FILE = "vapid-private.pem"
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=8)
# A VAPID token may live a day at most; one is reused until it has this little left.
_TOKEN_S = 12 * 3600
_TOKEN_MARGIN_S = 3600
MAX_ENDPOINT = 2048
MAX_ORIGIN = 300
# The push services a subscription's endpoint may be at: Chrome and the Chromium browsers (FCM), Firefox,
# Safari, and Edge (WNS). The bot POSTs to the endpoint a client names, so it goes nowhere else; a browser
# with another push service is refused at registration, and its host is added here.
PUSH_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com", "notify.windows.com")
# Answers of 401 or 403 in a row after which a subscription is given up (it was made with another key).
REFUSED_LIMIT = 3


def push_service(endpoint: object) -> str | None:
    """The host of *endpoint* when it is an https URL at a known push service, else None."""
    if not isinstance(endpoint, str) or len(endpoint) > MAX_ENDPOINT:
        return None
    try:
        url = urlsplit(endpoint)
        host = (url.hostname or "").lower()
        port = url.port
    except ValueError:
        return None
    if url.scheme != "https" or port not in (None, 443) or url.username or url.password:
        return None
    return host if any(host == known or host.endswith("." + known) for known in PUSH_HOSTS) else None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_or_create_key(data_dir: Path) -> ec.EllipticCurvePrivateKey:
    """The instance's VAPID key from ``<data_dir>/webpush/``, made (mode 600) when there is none.

    ``ValueError`` when the file is there and is not a P-256 key: the start goes on without Web Push and says
    so (``build_sender``).
    """
    return load_or_create_p256(data_dir / KEY_DIR / KEY_FILE, "Web Push")


def public_key(key: ec.EllipticCurvePrivateKey) -> str:
    """The key's public half as browsers take it: the uncompressed point, base64url without padding."""
    return _b64(key.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint))


def _header(headers: Mapping[str, str], name: str, default: str = "") -> str:
    if name in headers:
        return headers[name]
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return default


def subscription_origin(headers: Mapping[str, str]) -> str:
    """The origin of the page that registers: the subject Web Push names to the browser's push service."""
    origin = _header(headers, "origin")
    if origin.startswith(("https://", "http://")) and len(origin) <= MAX_ORIGIN:
        return origin
    return "https://" + _header(headers, "host", "localhost")


def checked_subscription(subscription: object, origin: str) -> str:
    """A client's subscription as it is stored (JSON, with the *origin* it registered from); ``ValueError`` when
    it is not one a push could be sent to.

    The endpoint must be ``https`` at one of the push services browsers
    use (``PUSH_HOSTS``): the bot POSTs to it, so a client must not be able
    to make it call anything else.
    """
    if not isinstance(subscription, dict):
        raise ValueError("subscription must be an object")
    endpoint, keys = subscription.get("endpoint"), subscription.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("subscription needs endpoint and keys")
    if push_service(endpoint) is None:
        raise ValueError("subscription.endpoint must be an https URL at a browser vendor's push service "
                         f"({', '.join(PUSH_HOSTS)})")
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    try:
        if len(_unb64(p256dh)) != 65 or len(_unb64(auth)) != 16:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError("subscription.keys must hold the browser's p256dh and auth") from None
    return json.dumps({"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}, "origin": origin})


def encrypt(payload: bytes, p256dh: str, auth: str) -> bytes:
    """*payload* for the browser holding these subscription keys (RFC 8291, ``aes128gcm``)."""
    return http_ece.encrypt(
        payload, salt=os.urandom(16), private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=_unb64(p256dh), auth_secret=_unb64(auth), version="aes128gcm",
    )


class WebPushSender:
    """Sends through each browser's push service, signed with the instance's VAPID key."""

    def __init__(self, key: ec.EllipticCurvePrivateKey, http: aiohttp.ClientSession) -> None:
        self._key = key
        self._http = http
        self.public_key = public_key(key)
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        # 401s and 403s in a row, by endpoint.
        self._refused: dict[str, int] = {}

    def _authorization(self, audience: str, subject: str) -> str:
        now = time.time()
        held = self._tokens.get((audience, subject))
        if held is None or held[1] - now < _TOKEN_MARGIN_S:
            expires = now + _TOKEN_S
            token = jwt.encode({"aud": audience, "exp": int(expires), "sub": subject}, self._key, algorithm="ES256")
            held = self._tokens[(audience, subject)] = (token, expires)
        return f"vapid t={held[0]}, k={self.public_key}"

    async def send(self, target: str, data: dict[str, str], *, ttl_s: int) -> str:
        try:
            subscription = json.loads(target)
            endpoint, keys = subscription["endpoint"], subscription["keys"]
            url = urlsplit(endpoint)
            if push_service(endpoint) is None:  # checked when it registered; never post anywhere else
                raise ValueError("the endpoint is not at a push service")
            body = encrypt(json.dumps(data, ensure_ascii=False).encode(), keys["p256dh"], keys["auth"])
            headers = {
                "Authorization": self._authorization(f"{url.scheme}://{url.netloc}", subscription["origin"]),
                "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                "TTL": str(int(ttl_s)), "Urgency": "high",
            }
        except Exception:  # noqa: BLE001 (a subscription that cannot be used is an error, not a crash)
            log.warning("Web Push could not be prepared for a stored subscription", exc_info=True)
            return ERROR
        try:
            async with self._http.post(endpoint, data=body, headers=headers, timeout=_HTTP_TIMEOUT,
                                       allow_redirects=False) as resp:
                if 200 <= resp.status < 300:
                    self._refused.pop(endpoint, None)
                    return OK
                if resp.status in (404, 410):
                    self._refused.pop(endpoint, None)
                    return UNREGISTERED  # the browser unsubscribed, or the subscription expired
                if resp.status in (401, 403):
                    # The push service does not accept this instance's key for the subscription: it was made
                    # with another one. The browser subscribes again when it next loads the app.
                    self._refused[endpoint] = self._refused.get(endpoint, 0) + 1
                    if self._refused[endpoint] >= REFUSED_LIMIT:
                        del self._refused[endpoint]
                        log.warning("Web Push: %s refused a subscription %d times; giving it up", url.hostname,
                                    REFUSED_LIMIT)
                        return UNREGISTERED
                # The endpoint's path is the subscription's secret: only the host is logged.
                log.warning("Web Push send failed: HTTP %s from %s", resp.status, url.hostname)
                return ERROR
        except Exception as exc:  # noqa: BLE001
            log.warning("Web Push send to %s failed: %s", url.hostname, type(exc).__name__)
            return ERROR


def build_sender(
    data_dir: Path, http: aiohttp.ClientSession, *, health: Health | None = None,
) -> WebPushSender | None:
    """The Web Push sender from ``<data_dir>/webpush/``; None when the key file cannot be read.

    A broken key file is logged and reported to *health* (subsystem
    ``webpush``), and startup goes on without Web Push so phones are
    unaffected.
    """
    try:
        return WebPushSender(load_or_create_key(data_dir), http)
    except (ValueError, OSError) as exc:
        # The bot runs without Web Push and says so (/status, one notice): phones are unaffected.
        log.error("Web Push is off: %s", exc)
        if health is not None:
            health.fail("webpush", f"Web Push is off: {exc}")
        return None
