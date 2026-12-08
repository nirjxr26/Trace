"""Canonical JSON serialization for forensic hashing and audit payloads."""

import json
import math
from datetime import UTC, datetime
from typing import Any, overload


def is_naive(dt: datetime) -> bool:
    """True when a datetime carries no usable UTC offset. Single source for the naive check."""
    return dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None


@overload
def coerce_utc(dt: datetime) -> datetime: ...


@overload
def coerce_utc(dt: None) -> None: ...


def coerce_utc(dt: datetime | None) -> datetime | None:
    """Coerce naive datetime to UTC, pass through aware as UTC. Single source."""
    if dt is None:
        return None
    if is_naive(dt):
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def coerce_utc_required(dt: datetime) -> datetime:
    """coerce_utc narrowed to a non-None argument, for type-checked non-optional callers."""
    return coerce_utc(dt)


def canonical_ts(dt: datetime) -> str:
    """UTC Zulu string single source for hashing, export, and anchors."""
    return coerce_utc_required(dt).isoformat().replace("+00:00", "Z")


_coerce_utc_required = coerce_utc_required


def parse_trailing_seq(value: str) -> int | None:
    """Trailing integer after a dash/number suffix, else None. Shared by anchors + sequences."""
    text = value.strip()
    if not text:
        return None
    tail = text.rsplit("-", 1)[-1] if "-" in text else text
    return int(tail) if tail.isdigit() else None


def _normalize_value(value: Any) -> Any:
    """Recursively normalize values for deterministic serialization."""
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError("Non-finite float not allowed in canonical JSON")
    if isinstance(value, datetime):
        return canonical_ts(value)
    if isinstance(value, dict):
        # json.dumps(sort_keys=True) does the ordering; normalisation only recurses.
        normalized_dict: dict[Any, Any] | None = None
        for key, item in value.items():
            normalized_item = _normalize_value(item)
            if normalized_dict is None:
                if normalized_item is item:
                    continue
                normalized_dict = dict(value)
            normalized_dict[key] = normalized_item
        return value if normalized_dict is None else normalized_dict
    if isinstance(value, (list, tuple)):
        normalized_list: list[Any] | None = None
        for index, item in enumerate(value):
            normalized_item = _normalize_value(item)
            if normalized_list is None:
                if normalized_item is item:
                    continue
                normalized_list = list(value)
            normalized_list[index] = normalized_item
        return value if normalized_list is None else normalized_list
    return value


def _canonical_text(obj: dict[str, Any]) -> str:
    return json.dumps(
        _normalize_value(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_json(obj: dict[str, Any]) -> bytes:
    """Serialize dict to canonical JSON bytes for hashing."""
    return _canonical_text(obj).encode("utf-8")


def canonical_json_str(obj: dict[str, Any]) -> str:
    """Canonical JSON text single source for export/audit payloads."""
    return _canonical_text(obj)
