"""Sealing of the values users give to secret requests (``secret_requests``; protocol 2.54).

The user's app encrypts the value on the device and only this process can open it, so whatever carries the request in
between (a CDN or tunnel that ends TLS, a proxy, the LAN) sees ciphertext. The scheme is ``claub-secret-v1``; its
exact bytes are in ``protocol/v2/README.md`` ("Sealed secrets"), which every client follows.

Two keys, both P-256:

- The instance's **identity** key, ``<data>/secrets/identity.pem`` (mode 600). It signs each request's one-time key.
  A client remembers its public half the first time it answers and warns when it changes, so nobody in between can
  pass off a key of their own later. It never decrypts anything. Losing the file makes a new key at the next start,
  and every client then asks its user to trust it.
- A **one-time** key per request (``RequestKey``), only in this process's memory and gone with the request: traffic
  recorded today cannot be opened later, whatever is stolen.
"""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from claude_assistant.key_files import load_or_create_p256

SCHEME = "claub-secret-v1"
KEY_DIR, KEY_FILE = "secrets", "identity.pem"
# A 4096-character value is at most 16 KiB of UTF-8, then padding and the tag.
_BOX_MAX = 20_000


class SealError(ValueError):
    """A sealed value that cannot be opened. The message says nothing of its content."""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: object) -> bytes:
    if not isinstance(text, str) or len(text) > _BOX_MAX * 2:
        raise SealError("the sealed value is malformed")
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise SealError("the sealed value is malformed") from None


def _public(key: ec.EllipticCurvePrivateKey) -> str:
    return _b64(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


class RequestKey:
    """One request's one-time key: what the app is shown (``seal``) and how its answer is opened."""

    def __init__(self, request_id: str, private: ec.EllipticCurvePrivateKey, seal: dict[str, str]) -> None:
        self._id, self._private, self.seal = request_id, private, seal

    def open(self, sealed: object) -> str:
        """The value in *sealed* (``SealedSecret``); ``SealError`` when it was not sealed for this request."""
        if not isinstance(sealed, dict):
            raise SealError("the sealed value is malformed")
        theirs, box = _unb64(sealed.get("key")), _unb64(sealed.get("box"))
        try:
            peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs)
        except ValueError:
            raise SealError("the sealed value is malformed") from None
        info = "\n".join((SCHEME, self._id, self.seal["key"], sealed["key"])).encode()
        okm = HKDF(hashes.SHA256(), 44, salt=None, info=info).derive(self._private.exchange(ec.ECDH(), peer))
        try:
            padded = AESGCM(okm[:32]).decrypt(okm[32:], box, self._id.encode())
            return padded[:padded.rindex(b"\x80")].decode()
        except (InvalidTag, ValueError):
            raise SealError("the value could not be opened: it was not sealed for this request") from None


class SecretIdentity:
    """The instance's identity key, which vouches for each request's one-time key."""

    def __init__(self, key: ec.EllipticCurvePrivateKey) -> None:
        self._key = key
        self.public = _public(key)

    @classmethod
    def load(cls, data_dir: Path) -> SecretIdentity:
        """The identity in *data_dir*, made when there is none; ``ValueError`` when its file is not a P-256 key."""
        return cls(load_or_create_p256(data_dir / KEY_DIR / KEY_FILE, "secret request identity"))

    @property
    def fingerprint(self) -> str:
        """How the apps show the key: the start of its SHA-256, in groups of four."""
        digest = hashlib.sha256(_unb64(self.public)).hexdigest()[:16]
        return " ".join(digest[i:i + 4] for i in range(0, 16, 4))

    def for_request(self, request_id: str, label: str, reason: str) -> RequestKey:
        """A one-time key for a request, signed together with what the user is shown (neither text has a newline)."""
        private = ec.generate_private_key(ec.SECP256R1())
        key = _public(private)
        signed = "\n".join((SCHEME, request_id, label, reason, key)).encode()
        r, s = decode_dss_signature(self._key.sign(signed, ec.ECDSA(hashes.SHA256())))
        signature = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return RequestKey(request_id, private, {"key": key, "identity": self.public, "signature": signature})
