"""Passphrase-encrypted evidence bundles. PBKDF2-SHA256 + AES-GCM, JSON envelope."""

import json
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from trace_core.core.errors import ValidationError
from trace_core.core.sealed import ALGORITHM, KDF_ITERATIONS, b64, derive_key, kdf_iterations_valid, unb64


def _unb64(text: str) -> bytes:
    try:
        return unb64(text)
    except Exception as e:
        raise ValidationError("Bundle is not valid encrypted evidence.") from e


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    """Seal plaintext for off-host transport. Empty passphrases refused."""
    if not passphrase:
        raise ValidationError("A non-empty passphrase is required for encrypted export.")
    salt = os.urandom(16)
    key = derive_key(passphrase, salt, KDF_ITERATIONS)
    nonce = os.urandom(12)
    envelope = {
        "alg": ALGORITHM,
        "iterations": KDF_ITERATIONS,
        "salt": b64(salt),
        "nonce": b64(nonce),
        "ciphertext": b64(AESGCM(key).encrypt(nonce, data, None)),
    }
    return json.dumps(envelope).encode("ascii")


def decrypt_bytes(blob: bytes, passphrase: str) -> bytes:
    """Open a sealed bundle. Wrong passphrase and corruption share one error (no oracle)."""
    if not passphrase:
        raise ValidationError("A non-empty passphrase is required to open this bundle.")
    try:
        envelope = json.loads(blob.decode("ascii"))
        if envelope.get("alg") != ALGORITHM:
            # The writer stamps alg and the reader ignored it, so a bundle claiming a
            # different algorithm opened without complaint. Reject rather than ignore.
            raise ValidationError("Bundle algorithm does not match this build.")
        iterations = int(envelope.get("iterations", 0))
        if not kdf_iterations_valid(iterations):
            raise ValidationError("Bundle parameters outside acceptable range.")
        key = derive_key(passphrase, _unb64(envelope["salt"]), iterations)
        return AESGCM(key).decrypt(_unb64(envelope["nonce"]), _unb64(envelope["ciphertext"]), None)
    except ValidationError:
        raise
    except Exception as e:
        raise ValidationError("Cannot open bundle: wrong passphrase or corrupted file.") from e
