import threading
from pathlib import Path

from trace_core.core import keyid
from trace_core.core.fs import check_contained, ensure_dir
from trace_core.core.settings import settings

_TRUST_ROOT_CACHE: tuple[str, Path] | None = None
_TRUST_ROOT_LOCK = threading.Lock()

KEY_PREFIX = keyid.KEY_PREFIX


def _key_suffix(key_id: str) -> str:
    """Validated filename stem for a release key id. Grammar first, containment second.

    Key ids arrive from signed manifests and from operator input, both
    attacker-writable: `ed25519:` collapsed to the revoked directory itself and
    wrote a file where a directory belongs, silently un-revoking every key, and
    `ed25519:../../x` reached check_contained as a traversal.
    """
    from trace_core.updates.errors import UpdateVerificationError

    suffix = keyid.key_suffix(key_id)
    if not suffix:
        raise UpdateVerificationError(f"malformed release key id {key_id!r}")
    return suffix


def trust_root() -> Path:
    global _TRUST_ROOT_CACHE
    storage = Path(settings.storage_root)
    storage_root = str(storage)
    with _TRUST_ROOT_LOCK:
        cached = _TRUST_ROOT_CACHE
        if cached is not None and cached[0] == storage_root and cached[1].exists():
            return cached[1]
        root = ensure_dir(storage.parent / "trust" / "releases")
        _TRUST_ROOT_CACHE = (storage_root, root)
        return root


def _contained_key_path(key_id: str, relative: Path, what: str) -> Path:
    from trace_core.updates.errors import UpdateVerificationError

    root = trust_root()
    try:
        return check_contained(root / relative, root, what=what)
    except ValueError as e:
        raise UpdateVerificationError(f"refusing trust path for {key_id!r}") from e


def trust_key_path(key_id: str) -> Path:
    return _contained_key_path(key_id, Path(f"{_key_suffix(key_id)}.pub"), "trust key")


def revoked_path(key_id: str) -> Path:
    return _contained_key_path(key_id, Path("revoked") / _key_suffix(key_id), "revocation marker")
