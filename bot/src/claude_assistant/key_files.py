"""Private keys the instance makes for itself and keeps in its data folder: Web Push's (``webpush``) and the one that
vouches for secret requests (``secret_sealing``). They are not in the database or its backups, and never logged."""
from __future__ import annotations

import logging
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

log = logging.getLogger(__name__)


def load_or_create_p256(path: Path, purpose: str) -> ec.EllipticCurvePrivateKey:
    """The P-256 key in *path*, made (mode 600, its folder 700) when there is none; *purpose* names it in the log.

    A file that is there and cannot be read as a P-256 key raises ``ValueError``. Remove it to have a new key made.
    """
    directory = path.parent
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        # Written whole under another name, then given its name: a crash never leaves half a key, and a
        # start that got there first keeps its key (link does not replace).
        partial = directory / f"{path.name}.{os.getpid()}.partial"
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(partial, path)
                log.info("Made this instance's %s key (%s)", purpose, path)
            except FileExistsError:
                pass  # another start made it meanwhile: read that one
            except OSError:  # a filesystem without hard links
                if not path.exists():
                    os.rename(partial, path)
                    log.info("Made this instance's %s key (%s)", purpose, path)
        finally:
            partial.unlink(missing_ok=True)
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (ValueError, TypeError, OSError) as exc:
        raise ValueError(f"{path} is not a private key ({type(exc).__name__}); remove it to have a new one made") \
            from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError(f"{path} is not a P-256 key; remove it to have a new one made")
    return key
