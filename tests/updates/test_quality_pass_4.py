import json
from pathlib import Path


def test_failure_stage_follows_the_state_that_failed() -> None:
    from trace_core.updates.domain import UpdateFailureStage, UpdateState

    assert UpdateFailureStage.from_state(UpdateState.READY_TO_INSTALL) is UpdateFailureStage.STAGING
    assert UpdateFailureStage.from_state(UpdateState.MIGRATING) is UpdateFailureStage.MIGRATION
    assert UpdateFailureStage.from_state(UpdateState.RECOVERY_REQUIRED) is UpdateFailureStage.RECOVERY
    assert UpdateFailureStage.from_state(UpdateState.FAILED) is UpdateFailureStage.UNKNOWN


def test_safe_filename_rejects_dot_and_windows_drive_names() -> None:
    from trace_core.updates.verifier import is_safe_filename

    assert is_safe_filename("trace-1.5.0-py3-none-any.whl")
    assert not is_safe_filename(".")
    assert not is_safe_filename("C:payload.whl")
    assert not is_safe_filename("payload\x00.whl")


def test_non_finite_cache_timestamp_is_expired(temp_storage_root: Path) -> None:
    from trace_core.updates import cache

    path = cache.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"checked_at": float("nan"), "payload": {"available": True}}), encoding="utf-8")
    assert cache.read_check_cache() is None
