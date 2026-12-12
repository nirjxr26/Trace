import json
import math
from pathlib import Path
from typing import Any

from trace_core.core.clock import now_utc
from trace_core.core.fs import atomic_write_lines

TTL_SECONDS = 3600


def cache_path() -> Path:
    from trace_core.updates.marker import storage_state_path

    return storage_state_path("update-check.json")


def _now() -> float:
    """Current UTC timestamp in seconds, read through the shared clock.

    This used time.time() directly, so core.clock.set_clock could not age the cache
    and the TTL was untestable in-process.
    """
    return now_utc().timestamp()


def read_check_cache(max_age: int = TTL_SECONDS) -> dict[str, Any] | None:
    p = cache_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    payload = data.get("payload")
    if payload is not None and not isinstance(payload, dict):
        return None
    try:
        checked_at = float(data.get("checked_at", 0))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(checked_at):
        return None
    age = _now() - checked_at
    # A negative age means the stamp is ahead of us, so the entry stays fresh for as
    # long as the clock is behind. Treat clock skew as expired rather than trusted.
    if age < 0 or age > max_age:
        return None
    return data


def write_check_cache(data: dict[str, Any]) -> Path:
    from trace_core.updates.errors import UpdateError

    target = cache_path()
    try:
        payload = json.dumps({**data, "checked_at": _now()}, indent=2)
    except (TypeError, ValueError) as e:
        raise UpdateError(f"unserializable check cache: {e}") from e
    return atomic_write_lines(target, [payload])


def manifest_identity(target: str) -> dict[str, Any] | None:
    """Content identity for a manifest file. Always rehashes, by design.

    A (mtime, size) fast-path was removed: on coarse filesystems an equal-size
    rewrite inside one mtime tick reused the old sha and served a stale
    manifest for the full TTL — hiding even security releases. Manifests are
    capped at 1 MiB, so hashing costs milliseconds. Correctness over micro-perf.
    """
    from trace_core.updates.sources import is_http_url

    if is_http_url(target):
        return None
    from trace_core.core.fs import sha256_file

    try:
        stat = Path(target).stat()
        return {"sha256": sha256_file(target), "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
    except OSError:
        return None


def cache_valid_for(cached: dict[str, Any], target: str, channel: str, identity: dict[str, Any] | None = None) -> bool:
    if cached.get("manifest_path") != str(target) or cached.get("channel") != channel:
        return False
    current = identity if identity is not None else manifest_identity(target)
    if current is None:
        return False
    stored = cached.get("manifest_identity") or {}
    return all(stored.get(k) == v for k, v in current.items())
