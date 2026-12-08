import hashlib
from collections.abc import Buffer, Callable, Iterator
from typing import BinaryIO, Protocol

from trace_core.imaging.domain import ImagingBadRegion, ImagingInterruptedError, ImagingSourceReadError

PIECE_SIZE = 4 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
IMAGE_READ_FAILED = "Image read did not complete."


class RawSource(Protocol):
    def read(self, size: int, /) -> bytes: ...

    def seek(self, offset: int, /) -> object: ...


class HashLike(Protocol):
    def update(self, data: Buffer) -> None: ...

    def hexdigest(self) -> str: ...


Progress = Callable[[int, int], None]
ProgressWithDigest = Callable[[int, int, str], None]
Cancelled = Callable[[], bool]


def _read_chunk(source: RawSource, wanted: int, allowed: int) -> bytes:
    chunk = source.read(wanted)
    if chunk is None:
        raise BlockingIOError("Source read did not complete.")
    if not chunk:
        raise EOFError("Source ended before the expected byte count.")
    if len(chunk) > allowed:
        raise OSError("Source returned more bytes than requested.")
    return chunk


def _zero_bad_region(
    source: RawSource,
    wanted: int,
    absolute_offset: int,
    cause: str,
    bad_regions: list[ImagingBadRegion],
    on_bad_region: Callable[[ImagingBadRegion], None] | None,
) -> bytes:
    source.seek(absolute_offset + wanted)
    region = ImagingBadRegion(offset=absolute_offset, length=wanted, cause=cause[:512])
    bad_regions.append(region)
    if on_bad_region is not None:
        on_bad_region(region)
    return b"\0" * wanted


def _next_chunk(
    source: RawSource,
    wanted: int,
    absolute_offset: int,
    allowed: int,
    bad_regions: list[ImagingBadRegion],
    on_bad_region: Callable[[ImagingBadRegion], None] | None,
) -> bytes:
    try:
        return _read_chunk(source, wanted, allowed)
    except ImagingSourceReadError as exc:
        return _zero_bad_region(source, wanted, absolute_offset, str(exc), bad_regions, on_bad_region)


def _write_chunk(chunk: bytes, destination: BinaryIO, digest: HashLike) -> int:
    view = memoryview(chunk)
    written_total = 0
    while written_total < len(view):
        written = destination.write(view[written_total:])
        if written is None or written <= 0 or written > len(view) - written_total:
            raise OSError("Destination did not accept the requested bytes.")
        digest.update(view[written_total : written_total + written])
        written_total += written
    return written_total


def copy_raw_with_regions(
    source: RawSource,
    destination: BinaryIO,
    expected_bytes: int,
    *,
    offset: int = 0,
    progress: Progress | None = None,
    progress_with_digest: ProgressWithDigest | None = None,
    digest: HashLike | None = None,
    cancelled: Cancelled | None = None,
    on_bad_region: Callable[[ImagingBadRegion], None] | None = None,
) -> tuple[int, str, tuple[ImagingBadRegion, ...]]:
    if expected_bytes < 0:
        raise ValueError("Expected byte count must not be negative.")
    if offset < 0 or offset > expected_bytes:
        raise ValueError("Resume offset must lie inside the expected byte count.")

    hasher = digest if digest is not None else hashlib.sha256()
    bad_regions: list[ImagingBadRegion] = []
    copied = 0
    remaining = expected_bytes - offset

    while copied < remaining:
        if cancelled is not None and cancelled():
            raise ImagingInterruptedError("Acquisition cancelled; a resume checkpoint was written.")
        wanted = min(CHUNK_SIZE, remaining - copied)
        chunk = _next_chunk(source, wanted, offset + copied, remaining - copied, bad_regions, on_bad_region)
        copied += _write_chunk(chunk, destination, hasher)
        if progress_with_digest is not None:
            progress_with_digest(offset + copied, expected_bytes, hasher.hexdigest())
        if progress is not None:
            progress(offset + copied, expected_bytes)
    return copied, hasher.hexdigest(), tuple(bad_regions)


def copy_raw(source: RawSource, destination: BinaryIO, expected_bytes: int, **kwargs) -> tuple[int, str]:
    copied, digest, _ = copy_raw_with_regions(source, destination, expected_bytes, **kwargs)
    return copied, digest


def _chunks(stream: BinaryIO, size: int) -> Iterator[bytes]:
    while True:
        chunk = stream.read(size)
        if chunk is None:
            raise BlockingIOError(IMAGE_READ_FAILED)
        if not chunk:
            return
        yield chunk


def hash_stream(stream: BinaryIO, digest: HashLike | None = None) -> str:
    hasher = digest if digest is not None else hashlib.sha256()
    for chunk in _chunks(stream, CHUNK_SIZE):
        hasher.update(chunk)
    return hasher.hexdigest()


def verify_raw_with_pieces(
    image: BinaryIO, expected_bytes: int, expected_sha256: str, piece_size: int = PIECE_SIZE
) -> tuple[bool, tuple[str, ...]]:
    if expected_bytes < 0 or piece_size <= 0:
        raise ValueError("Byte count and piece size must be positive.")

    digest = hashlib.sha256()
    piece = hashlib.sha256()
    pieces: list[str] = []
    count = 0
    piece_count = 0
    for chunk in _chunks(image, piece_size):
        count += len(chunk)
        if count > expected_bytes:
            return False, ()
        digest.update(chunk)
        piece.update(chunk)
        piece_count += len(chunk)
        if piece_count == piece_size:
            pieces.append(piece.hexdigest())
            piece = hashlib.sha256()
            piece_count = 0
    if piece_count:
        pieces.append(piece.hexdigest())
    return count == expected_bytes and digest.hexdigest() == expected_sha256, tuple(pieces)
