"""The app's EC key pair. Tesla checks the public half at a fixed URL on your domain."""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

PUBLIC_KEY_PATH = "/.well-known/appspecific/com.tesla.3p.public-key.pem"
PRIVATE_KEY_FILE = "private-key.pem"


def load_or_create(directory: Path) -> ec.EllipticCurvePrivateKey:
    """Read the stored private key, creating it (prime256v1, owner-only permissions) on first run."""
    path = directory / PRIVATE_KEY_FILE
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        # nosemgrep: python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size # Tesla: P-256 only
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        # O_EXCL: never overwrite a key that Tesla may already be registered against.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem)
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise RuntimeError(f"{path} is not a prime256v1 EC private key")
    return key


def public_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def public_point_hex(pem: bytes) -> str:
    """Uncompressed point (04...) in hex, for comparing with what Tesla reports back."""
    key = serialization.load_pem_public_key(pem)
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint).hex()
