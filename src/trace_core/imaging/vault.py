import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, cast

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from trace_core.core import sealed_stream
from trace_core.core.errors import ValidationError
from trace_core.core.fs import fsync_dir
from trace_core.core.sealed import (
    ALGORITHM,
    derive_key,
    kdf_iterations_valid,
    unb64,
)
from trace_core.imaging.destination import (
    artifact_stat,
    publication_journal,
    publish_exclusive,
    read_checkpoint,
    unchanged,
    write_checkpoint,
)

AAD = b"trace-imaging-seal-v1"
SEAL_CHUNK_SIZE = 4 * 1024 * 1024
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
def _temp_output(target: Path, *, sealing: bool = False) -> Iterator[BinaryIO]:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            yield out
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        _publish(tmp, target, sealing=sealing)
        fsync_dir(target.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _context(path: Path) -> bytes:
    return b"trace-imaging-seal-v2:" + path.parent.name.encode("utf-8")


def recover_seal(path: Path, passphrase: str, digest: str) -> int:
    journal = read_checkpoint(publication_journal(path))
    initial = artifact_stat(path)
    if (
        not journal
        or journal.get("target") != [initial.st_dev, initial.st_ino]
        or journal.get("expected_bytes") != initial.st_size
    ):
        raise ValidationError("Cannot establish ownership of the existing seal. Preserve it for review.")
    with path.open("rb") as reader, open(os.devnull, "wb") as sink:
        info = sealed_stream.open_stream(reader, sink, passphrase, aad=_context(path))
    if info.plaintext_sha256 != digest or not unchanged(path, initial):
        raise ValidationError("The pending seal does not match this operation.")
    return initial.st_size


def seal_file(source: Path, target: Path, passphrase: str, plaintext_sha256: str) -> tuple[int, dict[str, str | int]]:
    sealed_stream._check_passphrase(passphrase)
    sealed_stream._check_chunk_size(SEAL_CHUNK_SIZE)
    with _temp_output(target, sealing=True) as out, source.open("rb") as reader:
        info = sealed_stream._seal_into(reader, out, passphrase, aad=_context(target), chunk_size=SEAL_CHUNK_SIZE)
        if info.plaintext_sha256 != plaintext_sha256:
            raise ValidationError("The image changed before it could be sealed.")
    return target.stat().st_size, {"alg": ALGORITHM, "version": 2}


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


def open_sealed(source: Path, target: Path, passphrase: str, operation_digest: str) -> str:
    try:
        with source.open("rb") as reader:
            prefix = reader.read(len(sealed_stream.MAGIC))
            reader.seek(0)
            if prefix == sealed_stream.MAGIC:
                with _temp_output(target) as out:
                    info = sealed_stream.open_stream(reader, out, passphrase, aad=_context(source))
                    if info.plaintext_sha256 != operation_digest:
                        raise ValidationError("Unsealed image does not match the operation digest.")
                return info.plaintext_sha256
            header, header_len = _read_header(reader)
            salt = _unb64(str(header["salt"]))
            nonce = _unb64(str(header["nonce"]))
            key = _derive_key(passphrase, salt, cast(int, header["iterations"]))
            expected_hash = str(header["plaintext_sha256"])
            tag = source.stat().st_size - header_len - GCM_TAG_BYTES
            if tag > (1 << 36) - 32:
                raise ValidationError("Legacy sealed image exceeds the supported message size.")
            if tag < 0:
                raise ValidationError("Sealed image body is missing.")
            decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).decryptor()
            decryptor.authenticate_additional_data(AAD)

            digest = hashlib.sha256()
            with _temp_output(target) as out:
                left = tag
                while left:
                    chunk = reader.read(min(SEAL_CHUNK_SIZE, left))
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
                if digest.hexdigest() != expected_hash or expected_hash != operation_digest:
                    raise ValidationError("Decrypted image does not match its recorded SHA-256.")
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("Cannot open sealed image: wrong passphrase or corrupted file.") from exc
    return expected_hash


def _publish(temp: Path, target: Path, *, sealing: bool) -> None:
    if target.exists():
        raise ValidationError("Refusing to overwrite an existing file.")
    journal = publication_journal(target) if sealing else None
    if journal:
        info = artifact_stat(temp)
        write_checkpoint(journal, {"target": [info.st_dev, info.st_ino], "expected_bytes": info.st_size})
    published = publish_exclusive(
        temp,
        target,
        exists_error=lambda: ValidationError("Refusing to overwrite an existing file."),
        write_error=lambda: ValidationError("The sealed image could not be written."),
        journal=journal,
    )
    if not os.path.samestat(published, artifact_stat(target)):
        raise ValidationError("The published output changed.")
    os.unlink(temp)
