import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable
from functools import wraps
from pathlib import Path

from trace_core.core.clock import now_utc
from trace_core.core.fs import atomic_write_lines, check_contained, ensure_dir, fsync_dir, read_json_record
from trace_core.updates.errors import UpdateVerificationError
from trace_core.updates.lock import update_lock

MAX_PARTIAL_RESUME_BYTES = 100 * 1024 * 1024
RETENTION_STAGING_DAYS = 7
RETENTION_BACKUPS = 3
_VERSION_DIR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")


def _update_locked[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    @wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with update_lock():
            return fn(*args, **kwargs)

    return wrapper


def releases_root(base: str | Path) -> Path:
    return ensure_dir(Path(base) / "releases")


def install_root() -> Path:
    """Single source for on-disk install tree. Sibling of storage_root so wipes preserve releases.

    Canonical layout (one map, others reference here):
      <parent>/install/  releases/<version>/ (immutable), staging/<tx>/ (mutable),
                         active-version (atomic pointer), previous-version, backups/
      <parent>/trust/releases/  release Ed25519 keys (0700/0600), revoked/ precedence
      <storage>/state/  update-check.json, update-active.json, artifacts/
      <storage>/update-result.json  last update result marker
    """
    from trace_core.core.settings import settings

    return Path(settings.storage_root).parent / "install"


def active_path(base: str | Path) -> Path:
    return Path(base) / "active-version"


def previous_path(base: str | Path) -> Path:
    return Path(base) / "previous-version"


def _read_pointer(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def read_active(base: str | Path) -> str | None:
    return _read_pointer(active_path(base))


def read_previous(base: str | Path) -> str | None:
    return _read_pointer(previous_path(base))


def _binding_path(staging_dir: Path, name: str) -> Path:
    from trace_core.updates.verifier import assert_safe_filename

    assert_safe_filename(name)
    return check_contained(staging_dir / f"{name}.partial.json", staging_dir)


def _read_binding(staging_dir: Path, name: str) -> dict | None:
    return read_json_record(_binding_path(staging_dir, name), root=staging_dir)


@_update_locked
def stage_artifact(
    src: Path,
    staging_dir: Path,
    expected_sha256: str | None = None,
    binding: dict | None = None,
) -> Path:
    ensure_dir(staging_dir)
    dst = check_contained(staging_dir / src.name, staging_dir)
    tmp = check_contained(staging_dir / f"{src.name}.partial", staging_dir)
    if expected_sha256 is None:
        raise UpdateVerificationError("staging requires an expected hash")
    staged_path = _stage_copy(src, staging_dir, dst, tmp, expected_sha256, binding)
    return staged_path


def _resume_offset(src: Path, staging_dir: Path, tmp: Path, expected_sha256: str | None, binding: dict | None) -> int:
    if not tmp.exists():
        return 0
    prior = _read_binding(staging_dir, src.name)
    src_size = src.stat().st_size
    tmp_size = tmp.stat().st_size
    # Resume only when binding matches; large partials restart to bound disk use.
    if (
        prior is None
        or binding is None
        or prior.get("transaction_id") != binding.get("transaction_id")
        or prior.get("release_id") != binding.get("release_id")
        or prior.get("expected_sha256") != expected_sha256
        or prior.get("expected_size") != src_size
        or tmp_size > MAX_PARTIAL_RESUME_BYTES
    ):
        tmp.unlink(missing_ok=True)
        _binding_path(staging_dir, src.name).unlink(missing_ok=True)
        return 0
    return tmp_size


def _hash_prefix(path: Path, digest: "hashlib._Hash") -> None:
    with path.open("rb") as existing:
        for chunk in iter(lambda: existing.read(1 << 20), b""):
            digest.update(chunk)


def _copy_from(src: Path, tmp: Path, offset: int, digest: "hashlib._Hash") -> None:
    with src.open("rb") as fin:
        fin.seek(offset)
        with tmp.open("ab" if offset else "wb") as fout:
            while True:
                chunk = fin.read(1 << 20)
                if not chunk:
                    break
                fout.write(chunk)
                digest.update(chunk)


def _write_binding(staging_dir: Path, src: Path, expected_sha256: str | None, binding: dict) -> None:
    record = {
        **binding,
        "filename": src.name,
        "expected_sha256": expected_sha256,
        "expected_size": src.stat().st_size,
    }
    atomic_write_lines(_binding_path(staging_dir, src.name), [json.dumps(record)])


def _copy_and_digest(src: Path, tmp: Path, offset: int) -> str:
    digest = hashlib.sha256()
    if offset:
        _hash_prefix(tmp, digest)
    _copy_from(src, tmp, offset, digest)
    return digest.hexdigest()


def _stage_copy(
    src: Path, staging_dir: Path, dst: Path, tmp: Path, expected_sha256: str | None, binding: dict | None
) -> Path:
    offset = _resume_offset(src, staging_dir, tmp, expected_sha256, binding)
    if offset == 0 and binding is not None:
        _write_binding(staging_dir, src, expected_sha256, binding)
    if _copy_and_digest(src, tmp, offset) != expected_sha256:
        tmp.unlink(missing_ok=True)
        _binding_path(staging_dir, src.name).unlink(missing_ok=True)
        raise UpdateVerificationError("staged artifact hash mismatch")
    tmp.replace(dst)
    _binding_path(staging_dir, src.name).unlink(missing_ok=True)
    return dst


def _reuse_release(
    target: Path, base: str | Path, version: str, expected: list[str] | None, release_meta: dict | None
) -> Path:
    existing = read_release_meta(base, version)
    stale = False
    if release_meta:
        stale = existing is None
        if existing is not None:
            stale = release_meta.get("release_id") != existing.get("release_id")
    incomplete = (
        not target.is_dir()
        or not any(target.iterdir())
        or bool(expected and any(not (target / f).exists() for f in expected))
    )
    if incomplete or stale:
        raise FileNotFoundError(f"staged release {version} cannot be reused; remove it and stage a fresh copy")
    return target


def _publish_release(
    src_dir: Path,
    tmp: Path,
    target: Path,
    version: str,
    expected: list[str] | None,
    release_meta: dict | None,
) -> Path:
    if tmp.exists():
        shutil.rmtree(tmp)
    from trace_core.updates.staging import STAGED_RECORD_FILENAME

    shutil.copytree(src_dir, tmp, ignore=shutil.ignore_patterns("*.partial", "*.partial.json", STAGED_RECORD_FILENAME))
    if expected:
        missing = [f for f in expected if not (tmp / f).exists()]
        if missing:
            shutil.rmtree(tmp)
            raise FileNotFoundError(f"incomplete release {version}: {missing}")
    if release_meta is not None:
        (tmp / "release.json").write_text(json.dumps(release_meta, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


@_update_locked
def stage_release(
    src_dir: Path,
    base: str | Path,
    version: str,
    expected: list[str] | None = None,
    release_meta: dict | None = None,
    *,
    reuse_existing: bool = False,
) -> Path:
    root = releases_root(base)
    target = check_contained(root / version, root)
    if target.exists():
        if not reuse_existing:
            raise FileExistsError(f"release {version} already staged; releases are immutable")
        return _reuse_release(target, base, version, expected, release_meta)
    tmp = check_contained(root / f".staging-{version}", root)
    return _publish_release(src_dir, tmp, target, version, expected, release_meta)


def _prune_staging(staging: Path, cutoff: float) -> None:
    if not staging.is_dir():
        return
    try:
        children = list(staging.iterdir())
    except OSError:
        return
    for child in children:
        try:
            info = child.stat()
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff:
            shutil.rmtree(child, ignore_errors=True)


def _prune_backups(backups: Path, keep_backups: int) -> None:
    if not backups.is_dir():
        return
    try:
        with os.scandir(backups) as entries:
            dated = [(entry.stat().st_mtime, Path(entry.path)) for entry in entries if entry.is_file()]
    except OSError:
        return
    dated.sort(key=lambda item: item[0], reverse=True)
    for _, stale in dated[keep_backups:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def prune_retention(base: str | Path, keep_backups: int = RETENTION_BACKUPS) -> None:
    """Single source for retention. Prunes old staging tx dirs and keeps N backups."""
    _prune_staging(Path(base) / "staging", now_utc().timestamp() - RETENTION_STAGING_DAYS * 86400)
    _prune_backups(Path(base) / "backups", keep_backups)


def read_release_meta(base: str | Path, version: str) -> dict | None:
    if not isinstance(version, str) or not _VERSION_DIR_RE.fullmatch(version):
        return None
    root = Path(base) / "releases"
    return read_json_record(root / version / "release.json", root=root)


def _set_active(base: str | Path, version: str) -> None:
    atomic_write_lines(active_path(base), [version])
    fsync_dir(Path(base))


def _require_complete_release(root: Path, version: str, message: str) -> None:
    target = check_contained(root / version, root)
    if not target.is_dir() or not any(target.iterdir()):
        raise FileNotFoundError(message)


@_update_locked
def activate(base: str | Path, version: str) -> None:
    root = releases_root(base)
    _require_complete_release(root, version, f"release {version} is not a complete staged release")
    current = read_active(base)
    if current and current != version:
        atomic_write_lines(previous_path(base), [current])
        fsync_dir(Path(base))
    _set_active(base, version)


@_update_locked
def rollback(base: str | Path) -> str:
    root = releases_root(base)
    previous = read_previous(base)
    if not previous:
        raise FileNotFoundError("no previous version to restore")
    _require_complete_release(root, previous, f"previous release {previous} is not intact")
    _set_active(base, previous)
    return previous
