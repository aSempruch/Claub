"""Seals a secret as a client does (2.54; README, "Sealed secrets"), written from the README alone."""
import base64

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def point(text: str) -> ec.EllipticCurvePublicKey:
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(text))


def verify(request: dict) -> None:
    """Raises ``InvalidSignature`` unless the request's identity vouches for its key, label and reason."""
    seal, raw = request["seal"], unb64(request["seal"]["signature"])
    assert len(raw) == 64
    signed = "\n".join(("claub-secret-v1", request["id"], request["label"], request["reason"], seal["key"]))
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    point(seal["identity"]).verify(der, signed.encode(), ec.ECDSA(hashes.SHA256()))


def seal(request: dict, value: str) -> dict:
    """*value* as the ``SealedSecret`` for *request*."""
    verify(request)
    mine = ec.generate_private_key(ec.SECP256R1())
    key = b64(mine.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
    info = "\n".join(("claub-secret-v1", request["id"], request["seal"]["key"], key)).encode()
    okm = HKDF(hashes.SHA256(), 44, None, info).derive(mine.exchange(ec.ECDH(), point(request["seal"]["key"])))
    padded = value.encode() + b"\x80"
    padded += bytes(-len(padded) % 256)
    return {"key": key, "box": b64(AESGCM(okm[:32]).encrypt(okm[32:], padded, request["id"].encode()))}
