import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, cast

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from trace_core.core.errors import ValidationError
from trace_core.core.fs import fsync_dir
from trace_core.core.sealed import (
    ALGORITHM,
    derive_key,
    kdf_iterations_valid,
    unb64,
)
from trace_core.core.sealed import (
    KDF_ITERATIONS as ITERATIONS,
)
from trace_core.core.sealed import (
    b64 as _b64,
)
from trace_core.imaging.destination import publish_exclusive
from trace_core.imaging.stream import CHUNK_SIZE

AAD = b"trace-imaging-seal-v1"
MAX_HEADER = 4096
GCM_TAG_BYTES = 16
_HEADER_MALFORMED = "Sealed image header is malformed."


def _unb64(text: str) -> bytes:
    try:
        return unb64(text, strict=True)
    except ValueError as exc:
        raise ValidationError(_HEADER_MALFORMED) from exc


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    if not passphrase:
        raise ValidationError("A non-empty passphrase is required for sealed images.")
    if not kdf_iterations_valid(iterations):
        raise ValidationError("Sealed image parameters outside acceptable range.")
    return derive_key(passphrase, salt, iterations)


@contextmanager
def _temp_output(target: Path) -> Iterator[BinaryIO]:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            yield out
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        _publish(tmp, target)
        fsync_dir(target.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def seal_file(source: Path, target: Path, passphrase: str, plaintext_sha256: str) -> tuple[int, dict[str, str | int]]:
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(passphrase, salt, ITERATIONS)
    header: dict[str, str | int] = {
        "alg": ALGORITHM,
        "iterations": ITERATIONS,
        "salt": _b64(salt),
        "nonce": _b64(nonce),
        "plaintext_sha256": plaintext_sha256,
    }
    header_line = json.dumps(header).encode("ascii") + b"\n"

    with _temp_output(target) as out:
        out.write(header_line)
        encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
        encryptor.authenticate_additional_data(AAD)
        digest = hashlib.sha256()
        with source.open("rb") as reader:
            while True:
                chunk = reader.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(encryptor.update(chunk))
        if digest.hexdigest() != plaintext_sha256:
            raise ValidationError("The image changed before it could be sealed.")
        out.write(encryptor.finalize())
        out.write(encryptor.tag)
    return target.stat().st_size, header


def _read_header(reader: BinaryIO) -> tuple[dict[str, object], int]:
    header_line = reader.readline(MAX_HEADER + 1)
    if len(header_line) > MAX_HEADER or not header_line.endswith(b"\n"):
        raise ValidationError("Sealed image header is missing or too large.")
    try:
        header = json.loads(header_line.decode("ascii"))
    except ValueError as exc:
        raise ValidationError(_HEADER_MALFORMED) from exc
    if not isinstance(header, dict):
        raise ValidationError(_HEADER_MALFORMED)
    if header.get("alg") != ALGORITHM:
        raise ValidationError("Sealed image algorithm does not match this build.")
    salt_text = header.get("salt")
    nonce_text = header.get("nonce")
    iterations = header.get("iterations")
    expected_hash = header.get("plaintext_sha256")
    if (
        not isinstance(salt_text, str)
        or not isinstance(nonce_text, str)
        or not isinstance(iterations, int)
        or not isinstance(expected_hash, str)
    ):
        raise ValidationError(_HEADER_MALFORMED)
    return header, len(header_line)


def open_sealed(source: Path, target: Path, passphrase: str) -> str:
    try:
        with source.open("rb") as reader:
            header, header_len = _read_header(reader)
            salt = _unb64(str(header["salt"]))
            nonce = _unb64(str(header["nonce"]))
            key = _derive_key(passphrase, salt, cast(int, header["iterations"]))
            expected_hash = str(header["plaintext_sha256"])
            tag = source.stat().st_size - header_len - GCM_TAG_BYTES
            if tag < 0:
                raise ValidationError("Sealed image body is missing.")
            decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).decryptor()
            decryptor.authenticate_additional_data(AAD)

            digest = hashlib.sha256()
            with _temp_output(target) as out:
                left = tag
                while left:
                    chunk = reader.read(min(CHUNK_SIZE, left))
                    if not chunk:
                        raise ValidationError("Sealed image body is truncated.")
                    plain = decryptor.update(chunk)
                    digest.update(plain)
                    out.write(plain)
                    left -= len(chunk)
                final_tag = reader.read(GCM_TAG_BYTES)
                if len(final_tag) != GCM_TAG_BYTES:
                    raise ValidationError("Sealed image tag is truncated.")
                tail = decryptor.finalize_with_tag(final_tag)
                if tail:
                    digest.update(tail)
                    out.write(tail)
                if digest.hexdigest() != expected_hash:
                    raise ValidationError("Decrypted image does not match its recorded SHA-256.")
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("Cannot open sealed image: wrong passphrase or corrupted file.") from exc
    return expected_hash


def _publish(temp: Path, target: Path) -> None:
    if target.exists():
        raise ValidationError(f"Refusing to overwrite existing file: {target}")
    publish_exclusive(
        temp,
        target,
        exists_error=lambda: ValidationError(f"Refusing to overwrite existing file: {target}"),
        write_error=lambda: ValidationError("The sealed image could not be written."),
    )
    os.unlink(temp)
