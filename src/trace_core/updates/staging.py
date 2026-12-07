import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trace_core.core.fs import (
    JsonFileVerdict,
    atomic_write_lines,
    classify_json_file,
    read_json_record,
    sha256_file,
)
from trace_core.core.logging import get_logger

REQUIRED_KEYS = (
    "release_id",
    "version",
    "filename",
    "expected_sha256",
    "actual_sha256",
    "signing_key_id",
    "verification",
)

STAGED_RECORD_FILENAME = "staged.json"
STAGED_SCHEMA = 1


@dataclass(frozen=True)
class StagedRecordVerdict:
    record: dict[str, Any] | None
    reason: str | None = None


def staged_record_path(staging_dir: str | Path) -> Path:
    return Path(staging_dir) / STAGED_RECORD_FILENAME


def write_staged_record(staging_dir: str | Path, record: dict[str, Any]) -> Path:
    from trace_core.updates.errors import UpdateError

    missing = [k for k in REQUIRED_KEYS if k not in record]
    if missing:
        raise UpdateError(f"incomplete staged record: {missing}")
    target = staged_record_path(staging_dir)
    record = {**record, "staged_schema": STAGED_SCHEMA}
    return atomic_write_lines(target, [json.dumps(record, indent=2)])


def read_staged_record(staging_dir: str | Path) -> StagedRecordVerdict:
    path = staged_record_path(staging_dir)
    try:
        present = path.is_file()
    except OSError:
        present = False
    if not present:
        return StagedRecordVerdict(None, "staged record missing")
    data = read_json_record(path, root=staging_dir)
    if data is None:
        verdict, _ = classify_json_file(path)
        if verdict is JsonFileVerdict.UNREADABLE:
            return StagedRecordVerdict(None, "staged record unreadable")
        return StagedRecordVerdict(None, "staged record corrupt")
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        return StagedRecordVerdict(None, f"staged record missing fields: {missing}")
    schema = data.get("staged_schema")
    if schema != STAGED_SCHEMA:
        return StagedRecordVerdict(None, f"unsupported staged schema {schema!r}")
    return StagedRecordVerdict(data)


def is_verified_stage(staging_dir: str | Path, artifact_path: str | Path) -> bool:
    verdict = read_staged_record(staging_dir)
    record = verdict.record
    if record is None:
        if verdict.reason is not None:
            get_logger().debug("staged record unusable", reason=verdict.reason)
        return False
    if record.get("verification") != "passed":
        return False
    if record.get("actual_sha256") != record.get("expected_sha256"):
        return False
    try:
        return sha256_file(artifact_path) == record["actual_sha256"]
    except OSError as exc:
        get_logger().debug("could not hash staged artifact", error=str(exc))
        return False
