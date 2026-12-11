"""System record spec shared by every bundle profile."""

from typing import Any

from trace_core.bundles.registry import RecordSpec, get_record, register_record

SYSTEM_KIND = "system"
SYSTEM_VERSION = 1


def _parse_system(payload: dict[str, Any]) -> dict[str, Any]:
    return payload


def ensure_system_record() -> RecordSpec:
    spec = get_record(SYSTEM_KIND)
    if spec is None:
        spec = register_record(RecordSpec(kind=SYSTEM_KIND, version=SYSTEM_VERSION, parse=_parse_system))
    return spec
