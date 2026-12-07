"""Passphrase sealing shared by audit bundles and imaging artifacts."""

import base64
from typing import Literal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

Algorithm = Literal["AES-256-GCM/PBKDF2-SHA256-600k"]
ALGORITHM: Algorithm = "AES-256-GCM/PBKDF2-SHA256-600k"
KDF_ITERATIONS = 600_000
MIN_KDF_ITERATIONS = 1_000
MAX_KDF_ITERATIONS = 5_000_000


def kdf_iterations_valid(iterations: int) -> bool:
    return MIN_KDF_ITERATIONS <= iterations <= MAX_KDF_ITERATIONS


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(text: str, *, strict: bool = False) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=strict)


def derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations).derive(
        passphrase.encode("utf-8")
    )
