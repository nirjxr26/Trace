import base64
import hashlib
import io
import json
import struct
import tracemalloc
from collections.abc import Buffer, Callable
from pathlib import Path
from typing import BinaryIO, cast

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from trace_core.core import sealed_stream
from trace_core.core.errors import ValidationError
from trace_core.core.sealed import ALGORITHM, MAX_KDF_ITERATIONS, MIN_KDF_ITERATIONS, derive_key
from trace_core.core.sealed_stream import (
    DEFAULT_CHUNK_SIZE,
    MAGIC,
    MAX_CHUNK_SIZE,
    MAX_HEADER,
    armor_stream,
    dearmor_stream,
    open_file,
    open_stream,
    seal_file,
    seal_stream,
)

pytestmark = pytest.mark.unit

PASSPHRASE = "correct horse battery staple"
_OPEN_FAILED = "wrong passphrase or corrupted"
_ARMOR_FAILED = "Armored sealed stream is malformed"
_BEGIN = "-----BEGIN TRACE SEALED-----"
_END = "-----END TRACE SEALED-----"


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sealed_stream, "KDF_ITERATIONS", MIN_KDF_ITERATIONS)


def _seal(
    data: bytes,
    *,
    aad: bytes = b"",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    passphrase: str = PASSPHRASE,
) -> bytes:
    target = io.BytesIO()
    seal_stream(io.BytesIO(data), target, passphrase, aad=aad, chunk_size=chunk_size)
    return target.getvalue()


def _open(blob: bytes, *, aad: bytes = b"", passphrase: str = PASSPHRASE) -> bytes:
    target = io.BytesIO()
    open_stream(io.BytesIO(blob), target, passphrase, aad=aad)
    return target.getvalue()


def _header_end(blob: bytes) -> int:
    header_length = struct.unpack("<I", blob[len(MAGIC) : len(MAGIC) + 4])[0]
    return len(MAGIC) + 4 + header_length


def _rewrite_header(blob: bytes, mutate: Callable[[dict[str, object]], None]) -> bytes:
    start = len(MAGIC) + 4
    header = json.loads(blob[start : _header_end(blob)])
    mutate(header)
    encoded = json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return MAGIC + struct.pack("<I", len(encoded)) + encoded + blob[_header_end(blob) :]


def _roundtrip(
    data: bytes,
    *,
    aad: bytes = b"",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    passphrase: str = PASSPHRASE,
) -> bytes:
    sealed = io.BytesIO()
    info = seal_stream(io.BytesIO(data), sealed, passphrase, aad=aad, chunk_size=chunk_size)
    assert info.plaintext_sha256 == hashlib.sha256(data).hexdigest()
    sealed.seek(0)
    opened = io.BytesIO()
    opened_info = open_stream(sealed, opened, passphrase, aad=aad)
    assert opened_info == info
    return opened.getvalue()


def _armor(blob: bytes) -> str:
    target = io.StringIO()
    armor_stream(io.BytesIO(blob), target)
    return target.getvalue()


def _dearmor(text: str) -> bytes:
    target = io.BytesIO()
    dearmor_stream(io.StringIO(text), target)
    return target.getvalue()


def _split_frames(blob: bytes) -> tuple[bytes, list[bytes]]:
    end = _header_end(blob)
    frames = []
    position = end
    while position < len(blob):
        length = struct.unpack("<I", blob[position : position + 4])[0]
        frames.append(blob[position : position + 4 + length])
        position += 4 + length
    return blob[:end], frames


def _join_frames(header: bytes, frames: list[bytes]) -> bytes:
    return header + b"".join(frames)


def _stream_cipher(blob: bytes) -> tuple[AESGCM, bytes, bytes]:
    header = blob[len(MAGIC) + 4 : _header_end(blob)]
    fields = json.loads(header)
    salt = base64.b64decode(fields["salt"])
    prefix = base64.b64decode(fields["nonce_prefix"])
    return AESGCM(derive_key(PASSPHRASE, salt, fields["iterations"])), prefix, header


def _frame(
    aead: AESGCM,
    prefix: bytes,
    header: bytes,
    index: int,
    plaintext: bytes,
    *,
    final: bool,
    digest: str | None = None,
) -> bytes:
    flag = b"\x01" if final else b"\x00"
    suffix = digest.encode("ascii") if digest is not None else b""
    aad = header + struct.pack(">I", index) + flag + suffix
    sealed = aead.encrypt(prefix + struct.pack(">I", index), plaintext, aad)
    return struct.pack("<I", len(sealed)) + sealed


@pytest.mark.parametrize("data", [b"", b"tiny payload", bytes(range(256))])
def test_roundtrip_small(data: bytes) -> None:
    assert _roundtrip(data) == data


def test_roundtrip_multi_chunk() -> None:
    data = bytes(range(256)) * 16
    assert _roundtrip(data, chunk_size=1024) == data


@pytest.mark.parametrize("chunks", [1, 2, 3])
def test_roundtrip_exact_chunk_boundary(chunks: int) -> None:
    data = b"x" * (1024 * chunks)
    assert _roundtrip(data, chunk_size=1024) == data


def test_roundtrip_with_aad() -> None:
    assert _roundtrip(b"context bound", aad=b"case-42", chunk_size=1024) == b"context bound"


def test_roundtrip_with_non_ascii_passphrase() -> None:
    passphrase = "p\u00e4ssw\u00f6rd-\u65e5\u672c\u8a9e-\U0001f510"
    assert _roundtrip(b"non-ascii", passphrase=passphrase) == b"non-ascii"


def test_header_format() -> None:
    sealed = io.BytesIO()
    info = seal_stream(io.BytesIO(b"abc"), sealed, PASSPHRASE, aad=b"ctx")
    blob = sealed.getvalue()
    assert blob.startswith(MAGIC)
    header_length = struct.unpack("<I", blob[len(MAGIC) : len(MAGIC) + 4])[0]
    header = json.loads(blob[len(MAGIC) + 4 : len(MAGIC) + 4 + header_length])
    assert header["alg"] == ALGORITHM
    assert header["iterations"] == MIN_KDF_ITERATIONS
    assert header["chunk_size"] == DEFAULT_CHUNK_SIZE
    assert header["aad_sha256"] == hashlib.sha256(b"ctx").hexdigest()
    assert len(header["nonce_prefix"]) == 12
    assert info.algorithm == ALGORITHM


def test_empty_passphrase_is_refused() -> None:
    with pytest.raises(ValidationError, match="non-empty passphrase"):
        seal_stream(io.BytesIO(b"x"), io.BytesIO(), "")
    sealed = _seal(b"x")
    with pytest.raises(ValidationError, match="non-empty passphrase"):
        open_stream(io.BytesIO(sealed), io.BytesIO(), "")


def test_wrong_passphrase_is_refused() -> None:
    sealed = _seal(b"secret")
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_stream(io.BytesIO(sealed), io.BytesIO(), "wrong")


def test_two_seals_of_the_same_plaintext_differ() -> None:
    first = _seal(b"same plaintext")
    second = _seal(b"same plaintext")
    assert first != second
    first_header = json.loads(first[len(MAGIC) + 4 : _header_end(first)])
    second_header = json.loads(second[len(MAGIC) + 4 : _header_end(second)])
    assert first_header["nonce_prefix"] != second_header["nonce_prefix"]
    assert first_header["salt"] != second_header["salt"]


@pytest.mark.parametrize("cut", [1, 5, 20])
def test_truncated_final_chunk_is_refused(cut: int) -> None:
    sealed = _seal(b"payload")
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_stream(io.BytesIO(sealed[:-cut]), io.BytesIO(), PASSPHRASE)


def test_bit_flip_in_body_shares_the_open_error() -> None:
    sealed = bytearray(_seal(b"payload" * 100, chunk_size=1024))
    sealed[_header_end(bytes(sealed)) + 4] ^= 0xFF
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_stream(io.BytesIO(bytes(sealed)), io.BytesIO(), PASSPHRASE)


def test_tampered_trailer_is_refused() -> None:
    sealed = bytearray(_seal(b"payload"))
    sealed[-1] ^= 0xFF
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_stream(io.BytesIO(bytes(sealed)), io.BytesIO(), PASSPHRASE)


def test_trailer_aad_binds_the_plaintext_digest() -> None:
    data = b"payload" * 100
    blob = _seal(data, chunk_size=1024)
    aead, prefix, header = _stream_cipher(blob)
    _, frames = _split_frames(blob)
    index = len(frames) - 1
    trailer = frames[-1][4:]
    nonce = prefix + struct.pack(">I", index)
    digest = hashlib.sha256(data).hexdigest()
    good_aad = header + struct.pack(">I", index) + b"\x01" + digest.encode("ascii")
    assert aead.decrypt(nonce, trailer, good_aad) == b""
    wrong_digest = hashlib.sha256(b"other").hexdigest()
    wrong_aad = header + struct.pack(">I", index) + b"\x01" + wrong_digest.encode("ascii")
    with pytest.raises(InvalidTag):
        aead.decrypt(nonce, trailer, wrong_aad)


def test_changed_aad_is_refused() -> None:
    sealed = _seal(b"payload", aad=b"one")
    with pytest.raises(ValidationError, match="additional data"):
        open_stream(io.BytesIO(sealed), io.BytesIO(), PASSPHRASE, aad=b"two")


def test_missing_aad_is_refused() -> None:
    sealed = _seal(b"payload")
    with pytest.raises(ValidationError, match="additional data"):
        open_stream(io.BytesIO(sealed), io.BytesIO(), PASSPHRASE, aad=b"unexpected")


def test_changed_header_alg_is_refused() -> None:
    sealed = _seal(b"payload")
    tampered = _rewrite_header(sealed, lambda header: header.update({"alg": "AES-128-GCM"}))
    with pytest.raises(ValidationError, match="algorithm"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_oversized_header_is_refused() -> None:
    blob = MAGIC + struct.pack("<I", MAX_HEADER + 1) + b"{}"
    with pytest.raises(ValidationError, match="header is too large"):
        open_stream(io.BytesIO(blob), io.BytesIO(), PASSPHRASE)


def test_chunk_size_below_minimum_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"chunk_size": 0}))
    with pytest.raises(ValidationError, match="parameters"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_chunk_size_above_maximum_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"chunk_size": MAX_CHUNK_SIZE + 1}))
    with pytest.raises(ValidationError, match="parameters"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_iterations_below_minimum_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"iterations": MIN_KDF_ITERATIONS - 1}))
    with pytest.raises(ValidationError, match="parameters"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_iterations_above_maximum_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"iterations": MAX_KDF_ITERATIONS + 1}))
    with pytest.raises(ValidationError, match="parameters"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_unknown_header_key_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"extra": 1}))
    with pytest.raises(ValidationError, match="header is malformed"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


@pytest.mark.parametrize("name", ["aad_sha256", "alg", "chunk_size", "iterations", "nonce_prefix", "salt"])
def test_missing_header_key_is_refused(name: str) -> None:
    def drop(header: dict[str, object]) -> None:
        header.pop(name)

    tampered = _rewrite_header(_seal(b"payload"), drop)
    with pytest.raises(ValidationError, match="header is malformed"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_non_base64_salt_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"salt": "!!!"}))
    with pytest.raises(ValidationError, match="header is malformed"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


def test_non_base64_nonce_prefix_is_refused() -> None:
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"nonce_prefix": "!!!"}))
    with pytest.raises(ValidationError, match="header is malformed"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


@pytest.mark.parametrize("length", [7, 9])
def test_nonce_prefix_of_wrong_length_is_refused(length: int) -> None:
    encoded = base64.b64encode(b"n" * length).decode("ascii")
    tampered = _rewrite_header(_seal(b"payload"), lambda header: header.update({"nonce_prefix": encoded}))
    with pytest.raises(ValidationError, match="header is malformed"):
        open_stream(io.BytesIO(tampered), io.BytesIO(), PASSPHRASE)


@pytest.mark.parametrize("mutation", ["drop-middle", "swap", "replay", "extra-after-trailer"])
def test_reordered_or_replayed_frames_share_the_open_error(mutation: str) -> None:
    blob = _seal(b"y" * (1024 * 4), chunk_size=1024)
    header, frames = _split_frames(blob)
    if mutation == "drop-middle":
        tampered = frames[:1] + frames[2:]
    elif mutation == "swap":
        tampered = [frames[1], frames[0]] + frames[2:]
    elif mutation == "replay":
        tampered = [frames[0]] + frames
    else:
        tampered = frames + [frames[0]]
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_stream(io.BytesIO(_join_frames(header, tampered)), io.BytesIO(), PASSPHRASE)


def test_zero_length_non_final_chunk_is_refused() -> None:
    data = b"payload" * 200
    blob = _seal(data, chunk_size=1024)
    header_blob, frames = _split_frames(blob)
    aead, prefix, header = _stream_cipher(blob)
    index = len(frames) - 1
    crafted = frames[:-1] + [
        _frame(aead, prefix, header, index, b"", final=False),
        _frame(aead, prefix, header, index + 1, b"", final=True, digest=hashlib.sha256(data).hexdigest()),
    ]
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_stream(io.BytesIO(_join_frames(header_blob, crafted)), io.BytesIO(), PASSPHRASE)


def test_armor_roundtrip_preserves_sealed_bytes() -> None:
    blob = _seal(b"payload" * 100, chunk_size=1024)
    armored = _armor(blob)
    assert armored.startswith(_BEGIN + "\n")
    assert armored.rstrip().endswith(_END)
    assert all(len(line) <= 64 for line in armored.splitlines()[1:-1])
    assert _dearmor(armored) == blob


def test_armored_stream_opens() -> None:
    data = b"armored payload" * 100
    armored = _armor(_seal(data, chunk_size=1024))
    assert _open(_dearmor(armored)) == data


def test_armor_accepts_crlf_text() -> None:
    blob = _seal(b"crlf")
    armored = _armor(blob).replace("\n", "\r\n")
    assert _dearmor(armored) == blob


def test_armor_streams_source_in_bounded_chunks() -> None:
    source = _GeneratedReader(1024 * 1024)
    target = io.StringIO()
    armor_stream(cast(BinaryIO, source), target)
    assert source.max_request <= 64 * 1024
    assert _dearmor(target.getvalue()) == b"\xa5" * (1024 * 1024)


@pytest.mark.parametrize(
    "text",
    [
        "junk\n" + _BEGIN + "\nQUJD\n" + _END + "\n",
        _BEGIN + "\nQUJD\n" + _END + "\njunk\n",
        _BEGIN + "\n!!!!\n" + _END + "\n",
        _BEGIN + "\nQUJD\n",
        "QUJD\n" + _END + "\n",
        _BEGIN + "\nYQ==\nQUJD\n" + _END + "\n",
        _BEGIN + "\n" + _BEGIN + "\nQUJD\n" + _END + "\n",
    ],
)
def test_dearmor_rejects_malformed_armor(text: str) -> None:
    with pytest.raises(ValidationError, match=_ARMOR_FAILED):
        dearmor_stream(io.StringIO(text), io.BytesIO())


def test_file_helpers_roundtrip(tmp_path: Path) -> None:
    source = tmp_path / "plain.bin"
    sealed = tmp_path / "sealed.bin"
    opened = tmp_path / "opened.bin"
    payload = b"file payload" * 1000
    source.write_bytes(payload)
    info = seal_file(source, sealed, PASSPHRASE)
    opened_info = open_file(sealed, opened, PASSPHRASE)
    assert opened.read_bytes() == payload
    assert opened_info == info


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_open_file_failure_leaves_target_untouched(tmp_path: Path) -> None:
    sealed = tmp_path / "sealed.bin"
    seal_file(_write(tmp_path / "plain.bin", b"data"), sealed, PASSPHRASE)
    target = tmp_path / "target.bin"
    target.write_bytes(b"keep")
    with pytest.raises(ValidationError, match=_OPEN_FAILED):
        open_file(sealed, target, "wrong")
    assert target.read_bytes() == b"keep"
    assert list(tmp_path.glob("target.bin.*.tmp")) == []


def test_seal_file_failure_leaves_target_untouched(tmp_path: Path) -> None:
    source = _write(tmp_path / "plain.bin", b"data")
    target = tmp_path / "target.bin"
    target.write_bytes(b"keep")
    with pytest.raises(ValidationError, match="non-empty passphrase"):
        seal_file(source, target, "")
    assert target.read_bytes() == b"keep"
    assert list(tmp_path.glob("target.bin.*.tmp")) == []


class _FailingReader(io.RawIOBase):
    def __init__(self) -> None:
        super().__init__()
        self._calls = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        self._calls += 1
        if self._calls > 1:
            raise OSError("source failed")
        return b"x" * (size if size >= 0 else 1)


def test_seal_stream_failure_leaves_target_untouched() -> None:
    target = io.BytesIO(b"keep")
    target.seek(0, io.SEEK_END)
    with pytest.raises(OSError, match="source failed"):
        seal_stream(cast(BinaryIO, _FailingReader()), target, PASSPHRASE, chunk_size=1024)
    assert target.getvalue() == b"keep"


class _FailingSink(io.BytesIO):
    def __init__(self) -> None:
        super().__init__(b"keep")
        self.seek(0, io.SEEK_END)
        self._failed = False

    def write(self, data: Buffer, /) -> int:
        if self._failed:
            raise OSError("sink failed")
        self._failed = True
        super().write(memoryview(data)[:10])
        raise OSError("sink failed")


def test_seal_stream_target_failure_rolls_back() -> None:
    target = _FailingSink()
    with pytest.raises(OSError, match="sink failed"):
        seal_stream(io.BytesIO(b"payload"), target, PASSPHRASE)
    assert target.getvalue() == b"keep"


class _GeneratedReader(io.RawIOBase):
    def __init__(self, total: int) -> None:
        super().__init__()
        self._left = total
        self.max_request = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        self.max_request = max(self.max_request, size)
        count = min(size, self._left) if size >= 0 else self._left
        self._left -= count
        return b"\xa5" * count


class _CountingSink(io.BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def write(self, data: Buffer, /) -> int:
        written = memoryview(data).nbytes
        self.count += written
        return written

    def getvalue(self) -> bytes:
        raise AssertionError("the sealed output must not be materialized")


def _pattern_digest(total: int) -> str:
    digest = hashlib.sha256()
    left = total
    while left:
        size = min(DEFAULT_CHUNK_SIZE, left)
        digest.update(b"\xa5" * size)
        left -= size
    return digest.hexdigest()


def test_large_stream_stays_bounded(tmp_path: Path) -> None:
    total = 64 * 1024 * 1024
    source = _GeneratedReader(total)
    sink = _CountingSink()
    tracemalloc.start()
    try:
        info = seal_stream(cast(BinaryIO, source), sink, PASSPHRASE)
        _, seal_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert info.plaintext_sha256 == _pattern_digest(total)
    assert source.max_request <= DEFAULT_CHUNK_SIZE
    assert total < sink.count < total + 1024 * 1024
    assert seal_peak < 32 * 1024 * 1024

    sealed_path = tmp_path / "large.sealed"
    with sealed_path.open("wb") as out:
        seal_stream(cast(BinaryIO, _GeneratedReader(total)), out, PASSPHRASE)
    opened = _CountingSink()
    tracemalloc.start()
    try:
        with sealed_path.open("rb") as reader:
            opened_info = open_stream(reader, opened, PASSPHRASE)
        _, open_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert opened_info.plaintext_sha256 == info.plaintext_sha256
    assert opened.count == total
    assert open_peak < 32 * 1024 * 1024
