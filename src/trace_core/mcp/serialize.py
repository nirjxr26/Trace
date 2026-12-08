import json
from datetime import datetime
from enum import Enum
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from trace_core.mcp import MAX_RESPONSE_BYTES
from trace_core.mcp.errors import ToolFailure

_JSON_SCALARS = (str, int, float, bool, type(None))


def _json_native(value: Any) -> bool:
    kind = type(value)
    if kind is dict:
        return all(type(key) is str and _json_native(item) for key, item in value.items())
    if kind is list:
        return all(_json_native(item) for item in value)
    return kind in _JSON_SCALARS


def json_safe(value: Any) -> Any:
    if _json_native(value):
        return value
    if isinstance(value, BaseModel):
        return json_safe(value.model_dump(mode="json"))
    if isinstance(value, Enum):
        return json_safe(value.value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ToolFailure("INTERNAL", "A naive datetime reached the MCP serialization boundary.")
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [json_safe(item) for item in value]
    return value


def encode_payload(value: Any, *, pretty: bool = False) -> str:
    options: dict[str, Any] = {"ensure_ascii": False, "default": str}
    if pretty:
        return json.dumps(value, indent=2, **options)
    return json.dumps(value, separators=(",", ":"), **options)


def size_guard(payload: dict[str, Any]) -> dict[str, Any]:
    encoded = encode_payload(payload)
    if len(encoded) > MAX_RESPONSE_BYTES or (
        not encoded.isascii() and len(encoded.encode("utf-8")) > MAX_RESPONSE_BYTES
    ):
        raise ToolFailure(
            "RESPONSE_TOO_LARGE",
            f"The result exceeds the {MAX_RESPONSE_BYTES // 1024} KiB MCP limit. "
            "Narrow the query with filters or pagination.",
        )
    return payload


def to_result(payload: dict[str, Any]) -> dict[str, Any]:
    return size_guard(json_safe(payload))
