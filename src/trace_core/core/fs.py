"""Filesystem guardrails: restrictive permissions, containment, atomic writes."""

import csv
import json
import os
import re
import stat
import struct
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from enum import StrEnum
from pathlib import Path
from typing import IO, Any, NoReturn

from trace_core.core.logging import get_logger

_USER_SID: str | None = None
_TIGHTENED: dict[str, tuple[int, int]] = {}
_RECORD_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_SYSTEM_SID = "S-1-5-18"
_ADMINISTRATORS_SID = "S-1-5-32-544"
_EVERYONE_SID = "S-1-1-0"
_USERS_SID = "S-1-5-32-545"
_AUTHENTICATED_USERS_SID = "S-1-5-11"


def _windows_token_sid() -> str:
    """Current user SID straight from the process token, via Win32."""
    import ctypes
    import ctypes.wintypes as wintypes

    windll: Any = ctypes.WinDLL  # type: ignore[attr-defined]
    advapi32 = windll("advapi32", use_last_error=True)
    kernel32 = windll("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    kernel32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not kernel32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError("cannot open process token")
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, buffer, size.value, ctypes.byref(size)):
            raise OSError("cannot read process token")
        sid_pointer = ctypes.c_void_p(struct.unpack_from("P", buffer.raw, 0)[0])
        sid_text = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(sid_text)) or not sid_text.value:
            raise OSError("cannot convert user SID")
        try:
            return str(sid_text.value)
        finally:
            kernel32.LocalFree(sid_text)
    finally:
        kernel32.CloseHandle(token)


def _sid_from_whoami() -> str:
    """Current user SID parsed from `whoami /user` CSV output."""
    result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise OSError("cannot resolve the current user SID")
    rows = list(csv.reader(result.stdout.splitlines())) if result.stdout.strip() else []
    row = rows[0] if rows else []
    if len(row) < 2 or not row[1].startswith("S-"):
        raise OSError("cannot resolve the current user SID")
    return row[1].strip()


def _current_user_sid() -> str:
    global _USER_SID
    if _USER_SID is not None:
        return _USER_SID
    if os.name == "nt":
        try:
            _USER_SID = _windows_token_sid()
            return _USER_SID
        except (AttributeError, OSError, ValueError, struct.error) as exc:
            get_logger().debug("Windows token SID lookup failed; falling back to whoami", error=str(exc))
    _USER_SID = _sid_from_whoami()
    return _USER_SID


def _restrict_windows_acl(
    path: Path,
    *,
    directory: bool,
    recursive: bool = False,
    force: bool = False,
    info: os.stat_result | None = None,
) -> None:
    if os.name != "nt":
        return
    if info is None:
        try:
            info = path.stat()
        except OSError:
            return
    marker = (info.st_dev, info.st_ino)
    if not force and _TIGHTENED.get(str(path)) == marker:
        return
    sid = _current_user_sid()
    rights = "(OI)(CI)F" if directory else "F"
    commands: list[tuple[list[str], bool]] = [
        (["icacls", str(path), "/reset"], True),
        (["icacls", str(path), "/inheritance:r"], True),
        (
            [
                "icacls",
                str(path),
                "/grant:r",
                f"*{sid}:{rights}",
                f"*{_SYSTEM_SID}:{rights}",
                f"*{_ADMINISTRATORS_SID}:{rights}",
            ],
            True,
        ),
    ]
    if directory and path.is_dir() and recursive:
        commands.append(
            (
                [
                    "icacls",
                    str(path),
                    "/C",
                    "/T",
                    "/remove:g",
                    f"*{_EVERYONE_SID}",
                    f"*{_USERS_SID}",
                    f"*{_AUTHENTICATED_USERS_SID}",
                ],
                False,
            )
        )
    for argv, fatal in commands:
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        if result.returncode != 0 and fatal:
            get_logger().warning("owner-only ACL not applied", path=str(path), error=result.stderr.strip())
            return
    _TIGHTENED[str(path)] = marker


def ensure_dir(path: str | Path, mode: int = 0o700) -> Path:
    """mkdir -p with explicit owner-only mode. Fails loudly instead of inheriting umask."""
    target = Path(path)
    try:
        info = target.stat()
        created = False
    except OSError:
        target.mkdir(parents=True, exist_ok=True, mode=mode)
        info = target.stat()
        created = True
    else:
        if not stat.S_ISDIR(info.st_mode):
            target.mkdir(parents=True, exist_ok=True, mode=mode)
    current_mode = info.st_mode & 0o777
    desired = mode if created else current_mode & mode
    if desired != current_mode and (os.name != "nt" or (desired ^ current_mode) & 0o200):
        os.chmod(target, desired)
    if mode & 0o077 == 0:
        _restrict_windows_acl(target, directory=True, info=info)
    return target


def _apply_mode(path: Path, mode: int) -> None:
    current = path.stat().st_mode & 0o777
    if current == mode or (os.name == "nt" and not (mode ^ current) & 0o200):
        return
    os.chmod(path, mode)


def tighten_tree(path: str | Path) -> None:
    """Recursively remove broad ACL grants from an existing storage tree."""
    _restrict_windows_acl(Path(path), directory=True, recursive=True, force=True)


def _refuse(what: str) -> NoReturn:
    raise ValueError(f"Refusing {what} escaping storage root")


_ROOT_CACHE: dict[str, tuple[int, int, Path, Path]] = {}
_ROOT_CACHE_MAX = 64


def _resolved_root(base: Path, what: str) -> Path:
    try:
        base_abs = base.absolute()
    except OSError:
        _refuse(what)
    try:
        info = base.stat()
    except OSError:
        try:
            base_real = base.resolve()
        except OSError:
            _refuse(what)
        if base_real != base_abs:
            _refuse(what)
        return base_real
    cached = _ROOT_CACHE.get(str(base))
    if cached is not None and cached[0] == info.st_dev and cached[1] == info.st_ino and cached[2] == base_abs:
        return cached[3]
    try:
        base_real = base.resolve()
    except OSError:
        _refuse(what)
    if base_real != base_abs:
        _refuse(what)
    if len(_ROOT_CACHE) >= _ROOT_CACHE_MAX:
        _ROOT_CACHE.pop(next(iter(_ROOT_CACHE)))
    _ROOT_CACHE[str(base)] = (info.st_dev, info.st_ino, base_abs, base_real)
    return base_real


def _contained(path: str | Path, base_real: Path, what: str) -> Path:
    try:
        resolved = Path(path).resolve()
    except OSError:
        _refuse(what)
    try:
        resolved.relative_to(base_real)
    except ValueError:
        _refuse(what)
    return resolved


def check_contained(path: str | Path, root: str | Path, *, what: str = "path") -> Path:
    """Refuse paths escaping root. Backstop behind input validation.

    The root must resolve to its literal absolute form (H-21). Comparing against a
    resolved boundary made a symlinked root vacuously safe, because base became the
    link target, so every candidate beneath it compared as contained and the check
    could never fire. A root whose resolution differs is a symlinked root and is
    refused outright; only the candidate is resolved, so a candidate that is itself
    a symlink is resolved to its target and must still land inside the boundary.
    """
    return _contained(path, _resolved_root(Path(root), what), what)


def _refuse_device(what: str, reason: str) -> NoReturn:
    raise ValueError(f"Refusing {what} {reason}")


def check_device_contained(path: str | Path, root: str | Path = "/dev", *, what: str = "device") -> Path:
    """Containment for device nodes, where a symlink is legitimate identity [D17].

    `check_contained` deliberately compares the root literally and never resolves it, so
    that a symlinked root cannot make every candidate vacuously contained (H-21). That is
    correct for the storage and trust roots, and it rejects a real device node: Linux
    exposes stable identity at `/dev/disk/by-id/...`, which is a symlink *by design*, and
    the literal root `/dev/disk/by-id` would not contain its own resolved target
    `/dev/nvme0n1`.

    Here the root is a caller-declared device trust boundary that is resolved, so the
    by-id indirection is traversed and containment is judged on the real target. The
    check is therefore stronger than the literal comparison, not weaker: a link inside
    the trusted root is followed and must still land inside it.

    Separate from `check_contained` on purpose so this cannot be reached by a storage or
    trust-root call site. `file_lock` and its O_NOFOLLOW behaviour are untouched; a device
    node is not locked through this path.
    """
    base = Path(root)
    try:
        base_real = base.resolve(strict=True)
    except OSError:
        _refuse_device(what, "with unresolvable device root")
    if not base_real.is_dir():
        _refuse_device(what, "with non-directory device root")
    candidate = Path(path)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        _refuse_device(what, "that does not exist")
    if resolved == base_real:
        _refuse_device(what, "that is the device root itself")
    try:
        resolved.relative_to(base_real)
    except ValueError:
        _refuse_device(what, "escaping the trusted device root")
    return resolved


_HASH_CHUNK = 1024 * 1024


def sha256_file(path: str | Path) -> str:
    import hashlib

    target = Path(path)
    h = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_lines(
    path: str | Path,
    lines: Iterable[str],
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    mode: int = 0o600,
) -> Path:
    """Exclusive-create temp + fsync + atomic rename. Never follows symlinks, never partial."""

    def _write(handle: IO[Any]) -> None:
        for line in lines:
            handle.write(line)

    return _atomic_write(path, mode, _write, encoding, newline)


def atomic_write_stream(
    path: str | Path,
    write: Callable[[IO[Any]], None],
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    mode: int = 0o600,
) -> Path:
    """Callback sibling of atomic_write_lines: stream into the temp, publish only on success."""
    return _atomic_write(path, mode, write, encoding, newline)


def atomic_write_bytes(path: str | Path, data: bytes, *, mode: int = 0o600) -> Path:
    """Binary sibling of atomic_write_lines — the same write discipline, one implementation."""

    def _write(handle: IO[Any]) -> None:
        handle.write(data)

    return _atomic_write(path, mode, _write, "utf-8", None, binary=True)


def _atomic_write(
    path: str | Path,
    mode: int,
    write: Callable[[IO[Any]], None],
    encoding: str,
    newline: str | None,
    *,
    binary: bool = False,
) -> Path:
    """The single write discipline: temp in the same dir, fsync, chmod, atomic rename.

    Both public writers funnel through here, so the durability and no-follow-symlink
    guarantees cannot drift apart between the text and binary paths.
    """
    target = Path(path)
    ensure_dir(target.parent)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        handle: IO[Any]
        if binary:
            handle = os.fdopen(fd, "wb")
        else:
            handle = os.fdopen(fd, "w", encoding=encoding, newline=newline)
        with handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        _apply_mode(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def fsync_dir(path: str | Path) -> None:
    """Flush a directory entry so a rename/create survives a crash.

    fsyncing the file is not enough: the directory entry that names it may still be
    unflushed. Callers that write several files and then a pointer need this between
    steps, or the pointer can land while the files it points at do not.
    """
    try:
        fd = os.open(Path(path), os.O_RDONLY)
    except OSError:
        # Windows cannot open a directory handle at all; POSIX can and must.
        if os.name == "nt":
            return
        raise
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class JsonFileVerdict(StrEnum):
    OK = "ok"
    CORRUPT = "corrupt"
    UNREADABLE = "unreadable"


def classify_json_file(path: str | Path) -> tuple[JsonFileVerdict, dict[str, Any] | None]:
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return JsonFileVerdict.UNREADABLE, None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return JsonFileVerdict.CORRUPT, None
    if not isinstance(data, dict):
        return JsonFileVerdict.CORRUPT, None
    return JsonFileVerdict.OK, data


def sqlite_sidecars(path: str | Path) -> tuple[Path, Path]:
    base = Path(path)
    return Path(f"{base}-wal"), Path(f"{base}-shm")


def read_json_record(path: str | Path, root: str | Path) -> dict[str, Any] | None:
    """Read a JSON object, or None when absent, unreadable, or not an object.

    `root` is mandatory. A caller that derived part of `path` from file content must
    validate that content before calling; containment alone cannot sanitize a tainted
    path. Containment is rechecked before each filesystem probe for TOCTOU safety.
    """
    try:
        base_real = _resolved_root(Path(root), "path")
        target = _contained(path, base_real, "path")
        if not _safe_record_parts(target, base_real):
            return None
        if not _contained(target, base_real, "path").is_file():
            return None
        target = _contained(target, base_real, "path")
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _safe_record_parts(target: Path, base: Path) -> bool:
    """Reject path segments that a JSON field could turn into a traversal payload.

    Containment already resolves symlinks. This adds a literal-name gate so a value
    like `..%2f` decoded into a segment never reaches `is_file` or `read_text`.
    """
    try:
        relative = target.relative_to(base)
    except ValueError:
        return False
    return all(_RECORD_PART_RE.fullmatch(part) for part in relative.parts)


def _acquire(handle: int, blocking: bool) -> bool:
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(handle, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        except OSError:
            return False
        return True
    import fcntl  # type: ignore[import-not-found]

    try:
        fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
    except OSError:
        return False
    return True


def _release(handle: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl  # type: ignore[import-not-found]

            fcntl.flock(handle, fcntl.LOCK_UN)  # type: ignore[attr-defined]
    except OSError as exc:
        get_logger().debug("file lock release failed", error=str(exc))


def _open_lock_file(path: Path) -> IO[Any]:
    """Open a lock file without ever following a symlink.

    `open(path, "a+b")` follows symlinks, so a planted link at a lock path created the
    lock outside the intended directory — the opposite of atomic_write_lines' documented
    "never follows symlinks" contract, in the same module. O_NOFOLLOW makes an existing
    symlink a hard error; the read-only probe opens an existing file without a create race.
    """
    flags = os.O_RDWR | os.O_CREAT
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        try:
            return os.fdopen(os.open(path, flags | nofollow, 0o600), "r+b", closefd=True)
        except OSError:
            # On platforms without O_NOFOLLOW (notably Windows) fall through to a
            # read-only probe so an existing file is opened without a create race.
            pass
    try:
        return os.fdopen(os.open(path, os.O_RDONLY | nofollow), "r+b", closefd=True)
    except FileNotFoundError:
        return os.fdopen(os.open(path, flags | nofollow, 0o600), "r+b", closefd=True)


def file_lock(path: str | Path, *, blocking: bool = True, raise_on_fail: bool = True) -> AbstractContextManager[bool]:
    """Exclusive lock on `path`. Yields whether the lock was acquired.

    blocking=False makes acquisition non-blocking; raise_on_fail=False yields the
    failure instead of raising. The two former wrappers differed only in those two
    booleans, so they are one function now.
    """

    @contextmanager
    def _lock() -> Iterator[bool]:
        target = Path(path)
        ensure_dir(target.parent)
        handle = _open_lock_file(target)
        acquired = False
        try:
            try:
                _apply_mode(target, 0o600)
            except OSError as exc:
                get_logger().debug("cannot restrict lock file permissions", path=str(target), error=str(exc))
            acquired = _acquire(handle.fileno(), blocking)
            if not acquired and raise_on_fail:
                raise OSError(f"cannot acquire lock {path}")
            yield acquired
        finally:
            if acquired:
                _release(handle.fileno())
            handle.close()

    return _lock()


def try_file_lock(path: str | Path) -> AbstractContextManager[bool]:
    """Non-blocking lock that yields False rather than raising when contended."""
    return file_lock(path, blocking=False, raise_on_fail=False)
