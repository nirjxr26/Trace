"""Detection and streaming reads for the pre-container JSONL exports."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

from trace_core.bundles.errors import BundleFormatError

FORMAT_AUDIT = "audit"
FORMAT_DEVICES = "devices"

LEGACY_RECORD_VERSION = 1
LEGACY_AUDIT_HEADER = "legacy_audit_header"
LEGACY_AUDIT_EVENT = "legacy_audit_event"
LEGACY_DEVICE_HEADER = "legacy_device_header"
LEGACY_DEVICE_OBSERVATION = "legacy_device_observation"

_HEADER_KINDS = {FORMAT_AUDIT: LEGACY_AUDIT_HEADER, FORMAT_DEVICES: LEGACY_DEVICE_HEADER}
_RECORD_KINDS = {FORMAT_AUDIT: LEGACY_AUDIT_EVENT, FORMAT_DEVICES: LEGACY_DEVICE_OBSERVATION}

Source = Path | BinaryIO


def detect_legacy(first_line: str) -> str | None:
    text = first_line.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if "canonicalization" in data and "last_seq" in data:
        return FORMAT_AUDIT
    if data.get("spec") == "devices/1":
        return FORMAT_DEVICES
    return None


def _lines(source: Source) -> Iterator[str]:
    try:
        if isinstance(source, Path):
            with source.open("r", encoding="utf-8") as handle:
                yield from handle
            return
        source.seek(0)
        for raw in source:
            yield raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleFormatError("Legacy export is not valid UTF-8") from exc


def read_header(source: Source) -> dict[str, Any]:
    first = next(_lines(source), "")
    if detect_legacy(first) is None:
        raise BundleFormatError("Unrecognized legacy export header")
    return _parse_object(first, 1)


def iter_legacy(source: Source) -> Iterator[dict[str, Any]]:
    lines = _lines(source)
    first = next(lines, "")
    detected = detect_legacy(first)
    if detected is None:
        raise BundleFormatError("Unrecognized legacy export header")
    header = _parse_object(first, 1)
    yield {**header, "kind": _HEADER_KINDS[detected], "v": LEGACY_RECORD_VERSION}
    record_kind = _RECORD_KINDS[detected]
    for number, line in enumerate(lines, start=2):
        if not line.strip():
            continue
        yield {**_parse_object(line, number), "kind": record_kind, "v": LEGACY_RECORD_VERSION}


def _parse_object(line: str, number: int) -> dict[str, Any]:
    try:
        data = json.loads(line)
    except json.JSONDecodeError as exc:
        raise BundleFormatError(f"Invalid JSON on legacy line {number}") from exc
    if not isinstance(data, dict):
        raise BundleFormatError(f"Legacy line {number} is not a JSON object")
    return data
