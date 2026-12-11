"""Streaming passphrase-sealed containers: PBKDF2-SHA256 and chunked AES-256-GCM."""

import base64
import binascii
import hashlib
import json
import os
import struct
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TextIO, cast

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from trace_core.core.errors import ValidationError
from trace_core.core.fs import fsync_dir
from trace_core.core.sealed import ALGORITHM, KDF_ITERATIONS, b64, derive_key, kdf_iterations_valid, unb64

MAGIC = b"TRSEAL01"
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
MAX_CHUNK_SIZE = 64 * 1024 * 1024
MAX_HEADER = 4096
_TAG_BYTES = 16
_SALT_BYTES = 16
_NONCE_PREFIX_BYTES = 8
_MAX_CHUNKS = 0xFFFFFFFF
_STAGE_MEMORY = 1024 * 1024
_ARMOR_LINE = 64
_ARMOR_READ = 64 * 1024
_ARMOR_BEGIN = "-----BEGIN TRACE SEALED-----"
_ARMOR_END = "-----END TRACE SEALED-----"
_HEADER_KEYS = frozenset({"alg", "iterations", "salt", "nonce_prefix", "aad_sha256", "chunk_size"})
_HEADER_MALFORMED = "Sealed stream header is malformed."
_OPEN_FAILED = "Cannot open sealed stream: wrong passphrase or corrupted data."
_PARAMETERS = "Sealed stream parameters outside acceptable range."
_ARMOR_MALFORMED = "Armored sealed stream is malformed."


@dataclass(frozen=True)
class SealedInfo:
    algorithm: str
    iterations: int
    chunk_size: int
    plaintext_sha256: str


def _check_passphrase(passphrase: str) -> None:
    if not passphrase:
        raise ValidationError("A non-empty passphrase is required for sealed streams.")


def _check_chunk_size(chunk_size: int) -> None:
    if not 1 <= chunk_size <= MAX_CHUNK_SIZE:
        raise ValidationError(f"Chunk size must be between 1 and {MAX_CHUNK_SIZE} bytes.")


def _read_upto(reader: BinaryIO, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        piece = reader.read(size - len(data))
        if not piece:
            break
        data.extend(piece)
    return bytes(data)


def _copy_stream(source: BinaryIO, target: BinaryIO) -> None:
    while chunk := source.read(DEFAULT_CHUNK_SIZE):
        target.write(chunk)


def _deliver(staged: BinaryIO, target: BinaryIO) -> None:
    try:
        position = target.tell()
    except (AttributeError, OSError):
        position = None
    try:
        _copy_stream(staged, target)
    except BaseException:
        if position is not None:
            target.seek(position)
            target.truncate(position)
        raise


def _chunk_nonce(nonce_prefix: bytes, index: int) -> bytes:
    return nonce_prefix + struct.pack(">I", index)


def _chunk_aad(header: bytes, index: int, *, final: bool, plaintext_sha256: str | None = None) -> bytes:
    flag = b"\x01" if final else b"\x00"
    suffix = plaintext_sha256.encode("ascii") if plaintext_sha256 is not None else b""
    return b"".join((header, struct.pack(">I", index), flag, suffix))


def _write_frame(
    target: BinaryIO,
    aead: AESGCM,
    nonce_prefix: bytes,
    header: bytes,
    index: int,
    plaintext: bytes,
    *,
    final: bool,
    plaintext_sha256: str | None = None,
) -> None:
    sealed = aead.encrypt(
        _chunk_nonce(nonce_prefix, index),
        plaintext,
        _chunk_aad(header, index, final=final, plaintext_sha256=plaintext_sha256),
    )
    target.write(struct.pack("<I", len(sealed)))
    target.write(sealed)


def _read_frame(reader: BinaryIO, chunk_size: int) -> bytes | None:
    raw_length = _read_upto(reader, 4)
    if not raw_length:
        return None
    if len(raw_length) != 4:
        raise ValidationError(_OPEN_FAILED)
    length = struct.unpack("<I", raw_length)[0]
    if length < _TAG_BYTES or length > chunk_size + _TAG_BYTES:
        raise ValidationError(_OPEN_FAILED)
    frame = _read_upto(reader, length)
    if len(frame) != length:
        raise ValidationError(_OPEN_FAILED)
    return frame


def _encode_header(aad: bytes, salt: bytes, nonce_prefix: bytes, chunk_size: int) -> bytes:
    header = {
        "alg": ALGORITHM,
        "iterations": KDF_ITERATIONS,
        "salt": b64(salt),
        "nonce_prefix": b64(nonce_prefix),
        "aad_sha256": hashlib.sha256(aad).hexdigest() if aad else None,
        "chunk_size": chunk_size,
    }
    encoded = json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_HEADER:
        raise ValidationError("Sealed stream header is too large.")
    return encoded


def _header_b64(fields: dict[str, object], name: str) -> bytes:
    value = fields.get(name)
    if not isinstance(value, str):
        raise ValidationError(_HEADER_MALFORMED)
    try:
        return unb64(value, strict=True)
    except ValueError as exc:
        raise ValidationError(_HEADER_MALFORMED) from exc


def _decode_header(reader: BinaryIO, aad: bytes) -> tuple[bytes, int, bytes, bytes, int]:
    if _read_upto(reader, len(MAGIC)) != MAGIC:
        raise ValidationError("Not a sealed stream.")
    raw_length = _read_upto(reader, 4)
    if len(raw_length) != 4:
        raise ValidationError(_HEADER_MALFORMED)
    header_length = struct.unpack("<I", raw_length)[0]
    if header_length > MAX_HEADER:
        raise ValidationError("Sealed stream header is too large.")
    header = _read_upto(reader, header_length)
    if len(header) != header_length:
        raise ValidationError(_HEADER_MALFORMED)
    try:
        parsed = json.loads(header.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(_HEADER_MALFORMED) from exc
    if not isinstance(parsed, dict):
        raise ValidationError(_HEADER_MALFORMED)
    fields: dict[str, object] = parsed
    if set(fields) != _HEADER_KEYS:
        raise ValidationError(_HEADER_MALFORMED)
    if fields.get("alg") != ALGORITHM:
        raise ValidationError("Sealed stream algorithm does not match this build.")
    iterations = fields.get("iterations")
    if not isinstance(iterations, int) or isinstance(iterations, bool) or not kdf_iterations_valid(iterations):
        raise ValidationError(_PARAMETERS)
    chunk_size = fields.get("chunk_size")
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or not 1 <= chunk_size <= MAX_CHUNK_SIZE:
        raise ValidationError(_PARAMETERS)
    salt = _header_b64(fields, "salt")
    nonce_prefix = _header_b64(fields, "nonce_prefix")
    if not salt or len(nonce_prefix) != _NONCE_PREFIX_BYTES:
        raise ValidationError(_HEADER_MALFORMED)
    expected_aad = hashlib.sha256(aad).hexdigest() if aad else None
    if fields.get("aad_sha256") != expected_aad:
        raise ValidationError("Sealed stream additional data does not match.")
    return header, iterations, salt, nonce_prefix, chunk_size


def _seal_into(
    source: BinaryIO,
    target: BinaryIO,
    passphrase: str,
    *,
    aad: bytes,
    chunk_size: int,
) -> SealedInfo:
    salt = os.urandom(_SALT_BYTES)
    nonce_prefix = os.urandom(_NONCE_PREFIX_BYTES)
    key = derive_key(passphrase, salt, KDF_ITERATIONS)
    header = _encode_header(aad, salt, nonce_prefix, chunk_size)
    target.write(MAGIC)
    target.write(struct.pack("<I", len(header)))
    target.write(header)
    aead = AESGCM(key)
    digest = hashlib.sha256()
    index = 0
    while True:
        chunk = _read_upto(source, chunk_size)
        if not chunk:
            break
        digest.update(chunk)
        _write_frame(target, aead, nonce_prefix, header, index, chunk, final=False)
        index += 1
        if index > _MAX_CHUNKS:
            raise ValidationError("Sealed stream is too large.")
    plaintext_sha256 = digest.hexdigest()
    _write_frame(
        target,
        aead,
        nonce_prefix,
        header,
        index,
        b"",
        final=True,
        plaintext_sha256=plaintext_sha256,
    )
    return SealedInfo(
        algorithm=ALGORITHM,
        iterations=KDF_ITERATIONS,
        chunk_size=chunk_size,
        plaintext_sha256=plaintext_sha256,
    )


def seal_stream(
    source: BinaryIO,
    target: BinaryIO,
    passphrase: str,
    *,
    aad: bytes = b"",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> SealedInfo:
    _check_passphrase(passphrase)
    _check_chunk_size(chunk_size)
    with tempfile.SpooledTemporaryFile(max_size=_STAGE_MEMORY) as raw_staging:
        staging = cast(BinaryIO, raw_staging)
        info = _seal_into(source, staging, passphrase, aad=aad, chunk_size=chunk_size)
        staging.seek(0)
        _deliver(staging, target)
    return info


def open_stream(
    source: BinaryIO,
    target: BinaryIO,
    passphrase: str,
    *,
    aad: bytes = b"",
) -> SealedInfo:
    _check_passphrase(passphrase)
    header, iterations, salt, nonce_prefix, chunk_size = _decode_header(source, aad)
    key = derive_key(passphrase, salt, iterations)
    aead = AESGCM(key)
    digest = hashlib.sha256()
    index = 0
    current = _read_frame(source, chunk_size)
    if current is None:
        raise ValidationError(_OPEN_FAILED)
    try:
        while True:
            following = _read_frame(source, chunk_size)
            if following is None:
                plaintext_sha256 = digest.hexdigest()
                trailer = aead.decrypt(
                    _chunk_nonce(nonce_prefix, index),
                    current,
                    _chunk_aad(header, index, final=True, plaintext_sha256=plaintext_sha256),
                )
                if trailer:
                    raise ValidationError(_OPEN_FAILED)
                return SealedInfo(
                    algorithm=ALGORITHM,
                    iterations=iterations,
                    chunk_size=chunk_size,
                    plaintext_sha256=plaintext_sha256,
                )
            plain = aead.decrypt(
                _chunk_nonce(nonce_prefix, index),
                current,
                _chunk_aad(header, index, final=False),
            )
            if not plain:
                raise ValidationError(_OPEN_FAILED)
            digest.update(plain)
            target.write(plain)
            index += 1
            if index > _MAX_CHUNKS:
                raise ValidationError(_OPEN_FAILED)
            current = following
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(_OPEN_FAILED) from exc


def _armor_lines(target: TextIO, text: str) -> str:
    while len(text) >= _ARMOR_LINE:
        target.write(text[:_ARMOR_LINE])
        target.write("\n")
        text = text[_ARMOR_LINE:]
    return text


def armor_stream(source: BinaryIO, target: TextIO) -> None:
    target.write(_ARMOR_BEGIN + "\n")
    pending = ""
    carry = b""
    while True:
        piece = source.read(_ARMOR_READ)
        if not piece:
            break
        data = carry + piece
        cut = len(data) - len(data) % 3
        if cut:
            pending = _armor_lines(target, pending + base64.b64encode(data[:cut]).decode("ascii"))
        carry = data[cut:]
    if carry:
        pending = _armor_lines(target, pending + base64.b64encode(carry).decode("ascii"))
    if pending:
        target.write(pending)
        target.write("\n")
    target.write(_ARMOR_END + "\n")


def dearmor_stream(source: TextIO, target: BinaryIO) -> None:
    started = False
    ended = False
    padded = False
    pending = ""
    for raw_line in source:
        line = raw_line.strip()
        if ended:
            if line:
                raise ValidationError(_ARMOR_MALFORMED)
            continue
        if not started:
            if line == _ARMOR_BEGIN:
                started = True
            elif line:
                raise ValidationError(_ARMOR_MALFORMED)
            continue
        if line == _ARMOR_END:
            if pending:
                raise ValidationError(_ARMOR_MALFORMED)
            ended = True
            continue
        if not line:
            continue
        if line == _ARMOR_BEGIN or padded:
            raise ValidationError(_ARMOR_MALFORMED)
        pending += line
        cut = len(pending) - len(pending) % 4
        if not cut:
            continue
        block, pending = pending[:cut], pending[cut:]
        try:
            decoded = base64.b64decode(block, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValidationError(_ARMOR_MALFORMED) from exc
        if "=" in block:
            padded = True
        target.write(decoded)
    if not started or not ended:
        raise ValidationError(_ARMOR_MALFORMED)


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
        os.replace(tmp, target)
        fsync_dir(target.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def seal_file(source: Path, target: Path, passphrase: str, *, aad: bytes = b"") -> SealedInfo:
    with source.open("rb") as reader, _temp_output(target) as out:
        return seal_stream(reader, out, passphrase, aad=aad)


def open_file(source: Path, target: Path, passphrase: str, *, aad: bytes = b"") -> SealedInfo:
    with source.open("rb") as reader, _temp_output(target) as out:
        return open_stream(reader, out, passphrase, aad=aad)
