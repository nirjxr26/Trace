from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from trace_core.core.formatting import format_bytes

_GENERIC_ITEM_LIMIT = 20


def _compact(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _stamp(value: object) -> str:
    text = str(value or "")
    if len(text) >= 16 and text[10] == "T":
        return f"{text[:10]} {text[11:16]} UTC"
    return text


def _clip(value: object, limit: int = 240) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _present(values: list[str]) -> list[str]:
    return [value for value in values if value]


def _pager(payload: dict[str, Any]) -> str:
    pager = payload.get("pagination")
    if not isinstance(pager, dict):
        return ""
    parts = [f"{key} {pager[key]}" for key in ("total", "limit", "offset") if pager.get(key) is not None]
    return " · " + " · ".join(parts) if parts else ""


def _case_row(case: dict[str, Any]) -> str:
    return (
        f"  {str(case.get('number', '?')):<14} {str(case.get('status', '?')):<13} "
        f"{_clip(case.get('title', ''), 52):<54} {case.get('lead_examiner', '')}"
    ).rstrip()


def _case_block(case: dict[str, Any]) -> list[str]:
    lines = [f"{case.get('number')} · {case.get('status')} · {case.get('title')}"]
    meta = _present(
        [
            f"examiner {case['lead_examiner']}" if case.get("lead_examiner") else "",
            f"opened {_stamp(case.get('opened_at'))}",
            f"updated {_stamp(case.get('updated_at'))}",
            f"v{case.get('version')}" if case.get("version") is not None else "",
        ]
    )
    if meta:
        lines.append("  " + " · ".join(meta))
    if case.get("tags"):
        lines.append("  tags: " + ", ".join(str(tag) for tag in case["tags"]))
    if case.get("closed_at"):
        lines.append(
            f"  closed {_stamp(case['closed_at'])} by {case.get('closed_by') or '-'} · {case.get('closure_reason') or ''}"
        )
    if case.get("archived_at"):
        lines.append(f"  archived {_stamp(case['archived_at'])} by {case.get('archived_by') or '-'}")
    if case.get("description"):
        lines.append("  description: " + _clip(case["description"]))
    if case.get("notes"):
        lines.append("  notes: " + _clip(case["notes"]))
    lines.append(f"  id {case.get('id')}")
    return lines


def _case_text(payload: dict[str, Any]) -> str:
    if "items" in payload:
        items = payload.get("items") or []
        lines = [f"Cases · {len(items)} shown{_pager(payload)}"]
        lines.extend([_case_row(case) for case in items] or ["  (none)"])
        return "\n".join(lines)
    if "number" in payload:
        return "\n".join(_case_block(payload))
    if "archived" in payload:
        return f"{payload.get('identifier')} · archived"
    if "purged" in payload:
        return f"{payload.get('identifier')} · purged (permanent)"
    return _generic_text(payload)


def _payload_of(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("payload_json")
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _event_row(event: dict[str, Any]) -> str:
    subject = event.get("subject_case_number") or event.get("subject_device_serial") or event.get("subject_type") or ""
    return (
        f"  #{str(event.get('seq', '?')):<6} {_stamp(event.get('ts'))}  "
        f"{str(event.get('action', '')):<24} {event.get('actor', '')}  {subject}"
    ).rstrip()


def _event_block(event: dict[str, Any]) -> list[str]:
    subject = event.get("subject_case_number") or event.get("subject_device_serial") or ""
    lines = [f"#{event.get('seq')} · {event.get('action')} · {_stamp(event.get('ts'))}"]
    lines.append(f"  actor {event.get('actor')} · subject {event.get('subject_type')} {subject}".rstrip())
    if event.get("key_id"):
        lines.append(f"  key {event.get('key_id')}")
    payload = _payload_of(event)
    details = payload.get("details")
    if isinstance(details, dict) and details.get("command"):
        lines.append(f"  command {details['command']}")
    for key in ("changed", "reason", "before", "after"):
        if payload.get(key):
            lines.append(f"  {key}: {_clip(payload[key], 240)}")
    return lines


def _audit_text(payload: dict[str, Any]) -> str:
    if "items" in payload:
        items = payload.get("items") or []
        if items and "key_id" in items[0]:
            lines = [f"Signing keys · {len(items)}"]
            for entry in items:
                public = entry.get("public_key")
                tail = f" · {public}" if public and public != "-" else ""
                lines.append(f"  {entry.get('key_id')} · {entry.get('status')}{tail}")
            return "\n".join(lines)
        lines = [f"Audit events · {len(items)} shown{_pager(payload)}"]
        lines.extend([_event_row(event) for event in items] or ["  (none)"])
        return "\n".join(lines)
    if "seq" in payload:
        return "\n".join(_event_block(payload))
    if "key_id" in payload:
        return f"key {payload.get('key_id')} · {payload.get('status', 'active')}"
    return _generic_text(payload)


def _verify_text(payload: dict[str, Any]) -> str:
    summary = payload.get("summary")
    if summary:
        return str(summary)
    if payload.get("is_valid"):
        return f"Ledger valid · {payload.get('events_verified', 0)} events"
    return f"Ledger INVALID · mismatch at {payload.get('first_mismatch_seq')} ({payload.get('mismatch_type')})"


def _device_link_row(link: dict[str, Any]) -> str:
    return (
        f"  {link.get('case_number')} · {link.get('node')} · serial {link.get('serial') or '-'} · "
        f"{_stamp(link.get('linked_at'))} by {link.get('linked_by')}"
    )


def _device_items_text(items: list[dict[str, Any]], payload: dict[str, Any]) -> str:
    if not items:
        return "No items."
    first = items[0]
    if "node" in first and "kind" in first:
        lines = [f"Devices · {len(items)}"]
        for device in items:
            opt_in = " · real-hardware opt-in" if device.get("requires_real_hardware_opt_in") else ""
            lines.append(
                f"  {device.get('node')} · {device.get('kind')} · {format_bytes(device.get('size_bytes'))} · "
                f"{device.get('model_hint') or '-'}{opt_in}"
            )
        return "\n".join(lines)
    if "linked_at" in first:
        lines = [f"Case-device links · {len(items)}"]
        lines.extend(_device_link_row(link) for link in items)
        return "\n".join(lines)
    if "inspected_at" in first:
        lines = [f"Observations · {len(items)}"]
        for row in items:
            lines.append(
                f"  {row.get('node')} · {row.get('serial')} · {row.get('model')} · {_stamp(row.get('inspected_at'))}"
            )
        return "\n".join(lines)
    return _generic_text(payload)


def _observed_text(payload: dict[str, Any]) -> str:
    lines = [f"Observed devices · {len(payload)}"]
    for node, record in payload.items():
        lines.append(
            f"  {node} · {record.get('serial')} · {record.get('model')} · {format_bytes(record.get('capacity_bytes'))}"
        )
    return "\n".join(lines)


def _device_text(payload: dict[str, Any]) -> str:
    if "linked_at" in payload:
        return (
            f"{payload.get('case_number')} · {payload.get('node')} · serial {payload.get('serial') or '-'} · "
            f"{_stamp(payload.get('linked_at'))} by {payload.get('linked_by')}"
        )
    if "unlinked" in payload:
        return f"{payload.get('case_number')} · {payload.get('node')} · unlinked"
    if "items" in payload:
        return _device_items_text(payload.get("items") or [], payload)
    if payload and all(isinstance(value, dict) and "serial" in value for value in payload.values()):
        return _observed_text(payload)
    return _generic_text(payload)


def _status_text(payload: dict[str, Any]) -> str:
    database = payload.get("database") or {}
    operator = payload.get("operator") or {}
    return "\n".join(
        [
            f"Trace {payload.get('server_version')} · MCP {payload.get('protocol_version')} · {payload.get('transport')}",
            f"  database {'healthy' if database.get('healthy') else 'UNHEALTHY'} · {database.get('identity', '')}",
            f"  operator {operator.get('name')}@{operator.get('host')} ({operator.get('role')})",
        ]
    )


def _generic_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in payload.items():
        if value in (None, "", [], {}):
            continue
        if isinstance(value, dict):
            lines.append(f"{key}:")
            for child_key, child in value.items():
                if child not in (None, "", [], {}):
                    lines.append(f"  {child_key}: {_clip(child)}")
        elif isinstance(value, list):
            lines.append(f"{key}: {len(value)} item(s)")
            for item in value[:_GENERIC_ITEM_LIMIT]:
                lines.append(f"  {_clip(item)}")
        else:
            lines.append(f"{key}: {_clip(value)}")
    return "\n".join(lines) or "Done."


_RENDERERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "trace_status": _status_text,
    "trace_case_get": _case_text,
    "trace_case_list": _case_text,
    "trace_case_create": _case_text,
    "trace_case_update": _case_text,
    "trace_case_review": _case_text,
    "trace_case_close": _case_text,
    "trace_case_archive": _case_text,
    "trace_case_restore": _case_text,
    "trace_case_purge": _case_text,
    "trace_audit_list": _audit_text,
    "trace_audit_get": _audit_text,
    "trace_audit_keys_list": _audit_text,
    "trace_audit_keys_init": _audit_text,
    "trace_audit_keys_rotate": _audit_text,
    "trace_audit_verify": _verify_text,
    "trace_audit_export": _generic_text,
    "trace_audit_decrypt": _generic_text,
    "trace_export_create": _generic_text,
    "trace_export_list": _generic_text,
    "trace_export_verify": _generic_text,
    "trace_export_decrypt": _generic_text,
    "trace_device_list": _device_text,
    "trace_device_observed": _device_text,
    "trace_device_history": _device_text,
    "trace_device_links": _device_text,
    "trace_device_link": _device_text,
    "trace_device_unlink": _device_text,
    "trace_update_install": _generic_text,
    "trace_recovery": _generic_text,
    "trace_db_migrate": _generic_text,
    "trace_uninstall": _generic_text,
}


def format_tool_text(tool: str, payload: dict[str, Any]) -> str:
    if "code" in payload and "message" in payload:
        return _compact(payload)
    renderer = _RENDERERS.get(tool)
    return renderer(payload) if renderer is not None else _generic_text(payload)
