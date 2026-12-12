import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from trace_core.core.fs import JsonFileVerdict, classify_json_file, ensure_dir
from trace_core.core.logging import get_logger

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

    from trace_core.core.database.session import DatabaseSessionManager

TRUST_ANCHOR_NAME = "trust anchor"
STATE_FILES_NAME = "state files"


@dataclass
class SelfCheck:
    name: str
    ok: bool
    detail: str
    repaired: bool = False


def _guard(name: str, fn: Callable[[], SelfCheck]) -> SelfCheck:
    try:
        return fn()
    except Exception as exc:
        return SelfCheck(name, False, str(exc))


def _remove(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except OSError:
        return False


def state_file_paths() -> tuple[Path, ...]:
    from trace_core.updates.cache import cache_path
    from trace_core.updates.marker import marker_path, storage_state_path

    return (
        cache_path(),
        marker_path(),
        storage_state_path("update-active.json"),
    )


def artifact_cache_dir() -> Path:
    from trace_core.updates.marker import storage_state_path

    return ensure_dir(storage_state_path("artifacts"))


def check_trust_anchor() -> SelfCheck:
    from trace_core.updates import bootstrap
    from trace_core.updates.signing import import_release_pubkey
    from trace_core.updates.trust import trust_key_path

    def run() -> SelfCheck:
        from trace_core.updates.errors import UpdateVerificationError
        from trace_core.updates.signing import load_release_pubkey

        path = trust_key_path(bootstrap.KEY_ID)
        if path.exists():
            try:
                load_release_pubkey(bootstrap.KEY_ID)
                return SelfCheck(TRUST_ANCHOR_NAME, True, "present")
            except UpdateVerificationError as exc:
                if "revoked" in str(exc):
                    return SelfCheck(TRUST_ANCHOR_NAME, False, "revoked; not repaired")
                import_release_pubkey(bootstrap.PUBKEY_HEX)
                return SelfCheck(TRUST_ANCHOR_NAME, True, "repaired", repaired=True)
        import_release_pubkey(bootstrap.PUBKEY_HEX)
        return SelfCheck(TRUST_ANCHOR_NAME, True, "provisioned", repaired=True)

    return _guard(TRUST_ANCHOR_NAME, run)


def check_trust_dirs() -> SelfCheck:
    def run() -> SelfCheck:
        from trace_core.updates.trust import trust_root

        ensure_dir(trust_root() / "revoked")
        return SelfCheck("trust dirs", True, "present")

    return _guard("trust dirs", run)


def _state_file_verdict(path: Path) -> tuple[SelfCheck | None, bool]:
    """One state file: (failure to stop on, whether it was repaired)."""
    if not path.exists():
        return None, False
    verdict, _data = classify_json_file(path)
    if verdict is JsonFileVerdict.UNREADABLE:
        return (
            SelfCheck(
                STATE_FILES_NAME,
                False,
                f"could not read {path.name} - left in place, run `trace recovery`",
            ),
            False,
        )
    if verdict is JsonFileVerdict.CORRUPT:
        if not _remove(path):
            return SelfCheck(STATE_FILES_NAME, False, f"cannot remove corrupt {path.name}"), False
        return None, True
    return None, False


def check_state_json() -> SelfCheck:
    def run() -> SelfCheck:
        repaired = False
        for path in state_file_paths():
            failure, was_repaired = _state_file_verdict(path)
            if failure is not None:
                return failure
            repaired = repaired or was_repaired
        return SelfCheck(STATE_FILES_NAME, True, "reset" if repaired else "ok", repaired=repaired)

    return _guard(STATE_FILES_NAME, run)


def check_artifact_tmp() -> SelfCheck:
    def run() -> SelfCheck:
        removed = sum(1 for tmp in artifact_cache_dir().glob("*.tmp") if _remove(tmp))
        return SelfCheck("artifact tmp", True, f"removed {removed}" if removed else "clean", repaired=removed > 0)

    return _guard("artifact tmp", run)


def heal_schema_drift(manager: "DatabaseSessionManager") -> bool:
    """Re-apply an already-recorded migration whose verifier now fails.

    Every migration body is written idempotently (IF NOT EXISTS / ensure_column /
    create_all), so replaying one cannot corrupt a correct schema. On a machine where
    nothing was changed, the verifier cost is a handful of column/index lookups and no
    write happens.
    """
    from trace_core.core.database.migrations import MIGRATION_VERIFIERS, MIGRATIONS, apply_migrations

    healed: list[str] = []
    with manager.engine.connect() as conn:
        recorded = _recorded_versions(conn)
        for version, name, action in MIGRATIONS:
            verifier = MIGRATION_VERIFIERS.get(version)
            if verifier is None or version not in recorded:
                continue
            if verifier(conn):
                continue
            with manager.engine.begin() as fix:
                action(fix)
                if not verifier(fix):
                    raise RuntimeError(f"Migration {name} failed re-verification; rolled back, not repaired.")
            healed.append(name)
    if healed:
        apply_migrations(manager.engine)
    return bool(healed)


def _recorded_versions(conn: "Connection") -> set[int]:
    from sqlalchemy import select

    from trace_core.core.database.migrations import schema_migrations

    return set(conn.execute(select(schema_migrations.c.version)).scalars())


CHECKS = (check_trust_dirs, check_trust_anchor)
EXPLICIT_CHECKS = CHECKS + (check_state_json, check_artifact_tmp)

_LAST_HEAL = 0.0
_HEAL_INTERVAL = 300.0


def _maybe_heal() -> None:
    global _LAST_HEAL
    from trace_core.updates.lock import try_update_lock

    now = time.monotonic()
    if now - _LAST_HEAL < _HEAL_INTERVAL:
        return
    with try_update_lock() as held:
        if not held:
            return
        _LAST_HEAL = now
        log = get_logger()
        for result in run_self_heal(automatic=True):
            if not result.ok:
                log.warning("self-heal check failed", check=result.name, detail=result.detail)


def run_self_heal(*, automatic: bool = False) -> list[SelfCheck]:
    checks = CHECKS if automatic else EXPLICIT_CHECKS
    return [check() for check in checks]


def heal_trust_anchor() -> bool:
    return check_trust_anchor().repaired
