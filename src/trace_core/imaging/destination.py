import errno
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from trace_core.audit.signing import HMAC_KEY_ID, is_default_key, sign_bytes, verify_bytes
from trace_core.core.canonical import canonical_json
from trace_core.core.fs import check_contained, ensure_dir, fsync_dir
from trace_core.imaging.domain import (
    ImagingDestinationError,
    ImagingDestinationExistsError,
    ImagingInterruptedError,
    ImagingPublishError,
    ImagingReadbackFailedError,
)
from trace_core.imaging.stream import (
    CHUNK_SIZE,
    PIECE_SIZE,
    Cancelled,
    Progress,
    check_cancelled,
    verify_raw_with_pieces,
)

CHECKPOINT_NAME = "image.partial.checkpoint.json"
_PARTIAL_NAME = "image.partial"
_IMAGE_EXISTS = "The final image already exists; it was not overwritten."


def partial_path(operation_dir: Path) -> Path:
    return operation_dir / _PARTIAL_NAME


def checkpoint_path(operation_dir: Path) -> Path:
    return operation_dir / CHECKPOINT_NAME


def open_partial(path: Path, *, resume: bool = False) -> BinaryIO:
    flags = (os.O_RDWR if resume else os.O_WRONLY) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= 0 if resume else os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise ImagingDestinationExistsError("The partial image already exists; it was not overwritten.") from exc
    except OSError as exc:
        raise ImagingDestinationError(
            "The partial image could not be opened for resume."
            if resume
            else "The partial image could not be created exclusively."
        ) from exc
    return os.fdopen(fd, "r+b" if resume else "wb")


def _atomic_write(path: Path, data: bytes, publish: Callable[[Path, Path], None]) -> None:
    ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        publish(tmp, path)
        fsync_dir(path.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _replace(tmp: Path, path: Path) -> None:
    os.replace(tmp, path)


def write_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    data = {"checkpoint_version": 2, **payload}
    key, signature = sign_bytes(b"trace-imaging-checkpoint-v2\0" + canonical_json(data))
    if key == HMAC_KEY_ID and is_default_key():
        raise ImagingDestinationError("A trusted signing key is required for imaging checkpoints.")
    _atomic_write(path, canonical_json({**data, "key_id": key, "signature": signature}) + b"\n", _replace)


def read_checkpoint(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        artifact_stat(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("checkpoint_version") != 2:
            raise ImagingDestinationError("Untrusted legacy checkpoint. Preserve the artifacts for review.")
        if "operation_id" in data and "partial_identity" not in data:
            raise ImagingDestinationError("The resume checkpoint has no file identity.")
        key = data.pop("key_id", None)
        signature = data.pop("signature", None)
        if (
            not isinstance(key, str)
            or not isinstance(signature, str)
            or (key == HMAC_KEY_ID and is_default_key())
            or not verify_bytes(key, b"trace-imaging-checkpoint-v2\0" + canonical_json(data), signature)
        ):
            raise ImagingDestinationError("The imaging checkpoint signature is invalid.")
        return data
    except ImagingDestinationError:
        raise
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise ImagingDestinationError("The imaging checkpoint could not be validated.") from exc


def discard_checkpoint(path: Path) -> None:
    path.unlink(missing_ok=True)


def publication_journal(image: Path) -> Path:
    return image.with_name(image.name + ".publishing.json")


def artifact_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ImagingDestinationError("Expected a regular imaging artifact.")
    return info


def unchanged(path: Path, initial: os.stat_result) -> bool:
    current = artifact_stat(path)
    return (
        os.path.samestat(initial, current)
        and initial.st_size == current.st_size
        and initial.st_mtime_ns == current.st_mtime_ns
        and initial.st_ctime_ns == current.st_ctime_ns
    )


def require_space(directory: Path, size: int) -> None:
    if shutil.disk_usage(directory).free < size:
        raise ImagingDestinationError("Insufficient destination space for the image and recovery data.")


def publish_exclusive(
    temp: Path,
    target: Path,
    *,
    exists_error: Callable[[], Exception],
    write_error: Callable[[], Exception],
    journal: Path | None = None,
    cancelled: Cancelled | None = None,
    progress: Progress | None = None,
) -> os.stat_result:
    initial = artifact_stat(temp)
    try:
        os.link(temp, target)
    except FileExistsError:
        raise exists_error()
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP} and getattr(
            exc, "winerror", None
        ) not in {1, 50}:
            raise write_error() from exc
        return _copy_exclusive(
            temp,
            target,
            exists_error=exists_error,
            write_error=write_error,
            journal=journal,
            cancelled=cancelled,
            progress=progress,
        )
    if not os.path.samestat(initial, artifact_stat(target)):
        raise ImagingPublishError("Published link identity changed.")
    return initial


def _copy_exclusive(
    source: Path,
    target_path: Path,
    *,
    exists_error: Callable[[], Exception],
    write_error: Callable[[], Exception],
    journal: Path | None,
    cancelled: Cancelled | None,
    progress: Progress | None,
) -> os.stat_result:
    require_space(target_path.parent, source.stat().st_size)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target_path, flags, 0o600)
    except FileExistsError:
        raise exists_error()
    except OSError as exc:
        raise write_error() from exc
    owned = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as target, source.open("rb") as reader:
            initial = artifact_stat(source)
            if not os.path.samestat(initial, os.fstat(reader.fileno())):
                raise ImagingPublishError("The publication source changed.")
            if journal is not None:
                write_checkpoint(
                    journal,
                    {
                        "source": [initial.st_dev, initial.st_ino],
                        "target": [owned.st_dev, owned.st_ino],
                        "expected_bytes": initial.st_size,
                    },
                )
            done = 0
            while done < initial.st_size:
                check_cancelled(cancelled)
                chunk = reader.read(min(CHUNK_SIZE, initial.st_size - done))
                if not chunk or target.write(chunk) != len(chunk):
                    raise write_error()
                done += len(chunk)
                if progress is not None:
                    progress(done, initial.st_size)
            target.flush()
            os.fsync(target.fileno())
            if not unchanged(source, initial) or not os.path.samestat(owned, artifact_stat(target_path)):
                raise ImagingPublishError("Artifact changed during publication.")
            return os.fstat(target.fileno())
    except (OSError, ImagingInterruptedError) as exc:
        if target_path.exists() and os.path.samestat(owned, artifact_stat(target_path)):
            target_path.unlink()
            if journal is not None:
                journal.unlink(missing_ok=True)
            fsync_dir(target_path.parent)
        if isinstance(exc, ImagingInterruptedError):
            raise
        raise write_error() from exc


def publish_image(
    partial: Path, image: Path, *, cancelled: Cancelled | None = None, progress: Progress | None = None
) -> None:
    if image.is_symlink() or partial.is_symlink():
        raise ImagingDestinationError("An imaging artifact cannot be a symlink.")
    published = publish_exclusive(
        partial,
        image,
        exists_error=lambda: ImagingDestinationExistsError(_IMAGE_EXISTS),
        write_error=lambda: ImagingPublishError("The destination could not be published exclusively."),
        journal=publication_journal(image),
        cancelled=cancelled,
        progress=progress,
    )
    if not os.path.samestat(artifact_stat(image), published):
        raise ImagingPublishError("The published image is not the object that was written.")
    fsync_dir(image.parent)


def write_manifest(path: Path, data: bytes) -> None:
    _atomic_write(path, data, _publish_manifest)


def _publish_manifest(tmp: Path, path: Path) -> None:
    publish_exclusive(
        tmp,
        path,
        exists_error=lambda: ImagingDestinationExistsError("The manifest already exists; it was not overwritten."),
        write_error=lambda: ImagingDestinationError("The manifest could not be written."),
    )
    os.unlink(tmp)


def verify_image_with_pieces(
    path: Path,
    expected_bytes: int,
    expected_sha256: str,
    piece_size: int = PIECE_SIZE,
    *,
    cancelled: Cancelled | None = None,
    progress: Progress | None = None,
) -> tuple[bool, tuple[str, ...], str | None, int]:
    try:
        initial = artifact_stat(path)
        with path.open("rb") as handle:
            if not os.path.samestat(initial, os.fstat(handle.fileno())):
                raise ImagingReadbackFailedError("The image changed before readback.")
            result = verify_raw_with_pieces(
                handle, expected_bytes, expected_sha256, piece_size, cancelled=cancelled, progress=progress
            )
            if not unchanged(path, initial):
                raise ImagingReadbackFailedError("The image changed during readback.")
            return result
    except OSError as exc:
        raise ImagingReadbackFailedError("The image could not be read back for verification.") from exc


def relative_locator(root: Path, path: Path) -> str:
    resolved = check_contained(path, root, what="imaging artifact")
    return resolved.relative_to(Path(root).absolute()).as_posix()
