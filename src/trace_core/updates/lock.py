import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from trace_core.core.fs import file_lock, try_file_lock
from trace_core.core.settings import settings

_local = threading.local()
_MISSING = object()


@contextmanager
def thread_local_scope(local: threading.local, name: str, value: object) -> Iterator[None]:
    previous = getattr(local, name, _MISSING)
    setattr(local, name, value)
    try:
        yield
    finally:
        if previous is _MISSING:
            try:
                delattr(local, name)
            except AttributeError:
                pass
        else:
            setattr(local, name, previous)


@contextmanager
def _depth_scope() -> Iterator[bool]:
    depth = getattr(_local, "depth", 0)
    with thread_local_scope(_local, "depth", depth + 1):
        yield depth > 0


def lock_path() -> Path:
    """Update lock lives beside the state markers, not inside state/ (a held lock must be
    discoverable without entering the state dir it protects)."""
    return Path(settings.storage_root) / "update.lock"


@contextmanager
def _reentrant_lock(acquire: Callable[[], AbstractContextManager[bool]]) -> Iterator[bool]:
    with _depth_scope() as reentrant:
        if reentrant:
            yield True
            return
        with acquire() as held:
            yield held


@contextmanager
def update_lock() -> Iterator[None]:
    """Reentrant file lock. Thread-local depth only; cross-process authority is the lock file.

    storage_root must be on a local filesystem for fcntl/msvcrt correctness (NFS may not honor locks).
    Must be called from sync update paths; TUI async tasks must use anyio.to_thread.
    """
    with _reentrant_lock(lambda: file_lock(lock_path())):
        yield


@contextmanager
def try_update_lock() -> Iterator[bool]:
    with _reentrant_lock(lambda: try_file_lock(lock_path())) as held:
        yield held
