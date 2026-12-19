import hashlib
from collections.abc import Buffer, Callable
from typing import BinaryIO, Protocol

from trace_core.imaging.domain import ImagingBadRegion, ImagingInterruptedError, ImagingMediaError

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
PhaseProgress = Callable[[str, int, int], None]
Cancelled = Callable[[], bool]


def _read_chunk(source: RawSource, wanted: int) -> bytes:
    chunk = source.read(wanted)
    if chunk is None:
        raise BlockingIOError("Source read did not complete.")
    if not chunk:
        raise EOFError("Source ended before the expected byte count.")
    if len(chunk) > wanted:
        raise OSError("Source returned more bytes than requested.")
    return chunk


def check_cancelled(cancelled: Cancelled | None) -> None:
    if cancelled is not None and cancelled():
        raise ImagingInterruptedError("Acquisition cancelled; durable progress was preserved.")


def _next_chunk(
    source: RawSource,
    wanted: int,
    offset: int,
    regions: list[ImagingBadRegion],
    cancelled: Cancelled | None = None,
) -> bytes | bytearray:
    check_cancelled(cancelled)
    try:
        return _read_chunk(source, wanted)
    except ImagingMediaError:
        source.seek(offset)
    sector = int(getattr(source, "sector_size", 512))
    if sector <= 0:
        raise ValueError("Invalid source sector size.")
    output = bytearray(wanted)

    def recover(start: int, size: int) -> int:
        if size > sector:
            left = max(sector, (size // (2 * sector)) * sector)
            for position, length in ((start, left), (start + left, size - left)):
                check_cancelled(cancelled)
                try:
                    data = _read_chunk(source, length)
                except ImagingMediaError:
                    source.seek(offset + position)
                    count = recover(position, length)
                else:
                    output[position : position + len(data)] = data
                    count = len(data)
                if count != length:
                    return position - start + count
            return size
        check_cancelled(cancelled)
        try:
            data = _read_chunk(source, size)
        except ImagingMediaError as exc:
            source.seek(offset + start + size)
            cause = str(exc)[:512]
            if regions and regions[-1].offset + regions[-1].length == offset + start and regions[-1].cause == cause:
                previous = regions.pop()
                regions.append(ImagingBadRegion(offset=previous.offset, length=previous.length + size, cause=cause))
            else:
                regions.append(ImagingBadRegion(offset=offset + start, length=size, cause=cause))
            return size
        output[start : start + len(data)] = data
        return len(data)

    count = recover(0, wanted)
    del output[count:]
    return output


def _write_chunk(chunk: bytes | bytearray, destination: BinaryIO, digest: HashLike) -> int:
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
    digest: HashLike | None = None,
    cancelled: Cancelled | None = None,
    regions: list[ImagingBadRegion] | None = None,
) -> tuple[int, str, tuple[ImagingBadRegion, ...]]:
    if expected_bytes < 0:
        raise ValueError("Expected byte count must not be negative.")
    if offset < 0 or offset > expected_bytes:
        raise ValueError("Resume offset must lie inside the expected byte count.")

    hasher = digest if digest is not None else hashlib.sha256()
    bad_regions: list[ImagingBadRegion] = regions if regions is not None else []
    copied = 0
    remaining = expected_bytes - offset

    while copied < remaining:
        wanted = min(CHUNK_SIZE, remaining - copied)
        recovered: list[ImagingBadRegion] = []
        chunk = _next_chunk(source, wanted, offset + copied, recovered, cancelled)
        check_cancelled(cancelled)
        copied += _write_chunk(chunk, destination, hasher)
        bad_regions.extend(recovered)
        if progress is not None:
            progress(offset + copied, expected_bytes)
    return copied, hasher.hexdigest(), merge_regions(bad_regions)


def merge_regions(regions: list[ImagingBadRegion]) -> tuple[ImagingBadRegion, ...]:
    merged: list[ImagingBadRegion] = []
    for region in regions:
        if merged and merged[-1].offset + merged[-1].length == region.offset and merged[-1].cause == region.cause:
            previous = merged.pop()
            region = ImagingBadRegion(
                offset=previous.offset, length=previous.length + region.length, cause=region.cause
            )
        merged.append(region)
    return tuple(merged)


def copy_raw(source: RawSource, destination: BinaryIO, expected_bytes: int, **kwargs) -> tuple[int, str]:
    copied, digest, _ = copy_raw_with_regions(source, destination, expected_bytes, **kwargs)
    return copied, digest


def verify_raw_with_pieces(
    image: BinaryIO,
    expected_bytes: int,
    expected_sha256: str,
    piece_size: int = PIECE_SIZE,
    *,
    cancelled: Cancelled | None = None,
    progress: Progress | None = None,
) -> tuple[bool, tuple[str, ...], str | None, int]:
    if expected_bytes < 0 or piece_size <= 0:
        raise ValueError("Byte count and piece size must be positive.")

    digest = hashlib.sha256()
    piece = hashlib.sha256()
    pieces: list[str] = []
    count = 0
    piece_count = 0
    while True:
        check_cancelled(cancelled)
        chunk = image.read(piece_size - piece_count)
        if chunk is None:
            raise BlockingIOError(IMAGE_READ_FAILED)
        if not chunk:
            break
        count += len(chunk)
        if count > expected_bytes:
            return False, (), None, count
        digest.update(chunk)
        piece.update(chunk)
        piece_count += len(chunk)
        if progress is not None:
            progress(count, expected_bytes)
        if piece_count == piece_size:
            pieces.append(piece.hexdigest())
            piece = hashlib.sha256()
            piece_count = 0
    if piece_count:
        pieces.append(piece.hexdigest())
    observed = digest.hexdigest()
    return count == expected_bytes and observed == expected_sha256, tuple(pieces), observed, count
