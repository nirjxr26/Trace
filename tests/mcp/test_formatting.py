import json

import pytest

from trace_core.mcp.constants import ALL_TOOLS
from trace_core.mcp.formatting import _RENDERERS, format_tool_text

pytestmark = pytest.mark.unit

CASE = {
    "id": "abc",
    "opened_at": "2026-12-07T09:02:05.107034Z",
    "updated_at": "2026-12-07T09:02:17.678214Z",
    "is_deleted": False,
    "number": "2026-CR-0001",
    "title": "Alpha",
    "lead_examiner": "Ex",
    "status": "OPEN",
    "closed_at": None,
    "closed_by": None,
    "closure_reason": None,
    "archived_at": None,
    "archived_by": None,
    "version": 2,
    "description": "Probe case.",
    "notes": "Note.",
    "tags": ["ui"],
}
EVENT = {
    "seq": 7,
    "ts": "2026-12-07T09:02:17.746156Z",
    "action": "CASE_CREATED",
    "actor": "ex@host",
    "subject_type": "case",
    "subject_case_number": "2026-CR-0001",
    "subject_device_serial": None,
    "payload_json": json.dumps({"details": {"command": "mcp trace_case_create"}}),
    "key_id": "hmac-v1",
}
VERIFY_OK: dict[str, object] = {
    "is_valid": True,
    "events_verified": 30,
    "first_seq": 1,
    "last_seq": 30,
    "first_mismatch_seq": None,
    "mismatch_type": None,
    "sequence_gaps": [],
}
VERIFY_BAD = {
    "is_valid": False,
    "events_verified": 29,
    "first_mismatch_seq": 30,
    "mismatch_type": "signature",
    "sequence_gaps": [],
    "summary": (
        "Ledger INVALID: verification failed at seq 30 (signature). 29 events verified before the failure. "
        "The active signing key may not match the key that signed this record. "
        "Run `trace audit verify` on the workstation; do not edit the ledger."
    ),
}
STATUS = {
    "server_version": "0.6.6",
    "protocol_version": "2026-07-28",
    "database": {"identity": "postgresql+psycopg://postgres@localhost:5432/trace", "healthy": True},
    "operator": {"name": "nirja", "host": "nirjxr", "role": "admin"},
    "transport": "stdio",
}
ERROR = {"code": "NOT_FOUND", "message": "Case 'X' does not exist.", "retryable": False, "correlation_id": "abc"}


def test_every_tool_has_an_explicit_renderer() -> None:
    assert set(ALL_TOOLS) <= set(_RENDERERS)


@pytest.mark.parametrize(
    ("tool", "payload", "expected"),
    [
        (
            "trace_case_get",
            CASE,
            "2026-CR-0001 · OPEN · Alpha\n"
            "  examiner Ex · opened 2026-12-07 09:02 UTC · updated 2026-12-07 09:02 UTC · v2\n"
            "  tags: ui\n"
            "  description: Probe case.\n"
            "  notes: Note.\n"
            "  id abc",
        ),
        (
            "trace_case_list",
            {"items": [CASE], "pagination": {"limit": 50, "offset": 0, "returned": 1, "total": 9}},
            "Cases · 1 shown · total 9 · limit 50 · offset 0\n"
            "  2026-CR-0001   OPEN          Alpha                                                  Ex",
        ),
        (
            "trace_case_list",
            {"items": [], "pagination": {"limit": 50, "offset": 0, "returned": 0, "total": 0}},
            "Cases · 0 shown · total 0 · limit 50 · offset 0\n  (none)",
        ),
        (
            "trace_audit_list",
            {
                "items": [{key: EVENT[key] for key in ("seq", "ts", "action", "actor", "subject_case_number")}],
                "pagination": {"limit": 50, "offset": 0, "returned": 1, "total": 30},
            },
            "Audit events · 1 shown · total 30 · limit 50 · offset 0\n"
            "  #7      2026-12-07 09:02 UTC  CASE_CREATED             ex@host  2026-CR-0001",
        ),
        (
            "trace_audit_get",
            EVENT,
            "#7 · CASE_CREATED · 2026-12-07 09:02 UTC\n"
            "  actor ex@host · subject case 2026-CR-0001\n"
            "  key hmac-v1\n"
            "  command mcp trace_case_create",
        ),
        ("trace_audit_verify", VERIFY_OK, "Ledger valid · 30 events"),
        (
            "trace_audit_verify",
            VERIFY_BAD,
            "Ledger INVALID: verification failed at seq 30 (signature). 29 events verified before the failure. "
            "The active signing key may not match the key that signed this record. "
            "Run `trace audit verify` on the workstation; do not edit the ledger.",
        ),
        (
            "trace_status",
            STATUS,
            "Trace 0.6.6 · MCP 2026-07-28 · stdio\n"
            "  database healthy · postgresql+psycopg://postgres@localhost:5432/trace\n"
            "  operator nirja@nirjxr (admin)",
        ),
        (
            "trace_device_list",
            {
                "items": [
                    {
                        "node": "/dev/sda",
                        "kind": "OS",
                        "requires_real_hardware_opt_in": True,
                        "size_bytes": 512105932800,
                        "model_hint": "NVMe",
                        "serial": None,
                    }
                ]
            },
            "Devices · 1\n  /dev/sda · OS · 476.9 GB · NVMe · real-hardware opt-in",
        ),
        (
            "trace_device_observed",
            {"/dev/sda": {"serial": "S1", "model": "Micron", "capacity_bytes": 1024}},
            "Observed devices · 1\n  /dev/sda · S1 · Micron · 1.0 KB",
        ),
        (
            "trace_case_get",
            ERROR,
            '{"code":"NOT_FOUND","message":"Case \'X\' does not exist.","retryable":false,"correlation_id":"abc"}',
        ),
    ],
)
def test_rendered_text_is_stable(tool: str, payload: dict, expected: str) -> None:
    assert format_tool_text(tool, payload) == expected


def test_argument_errors_name_the_field() -> None:
    from pydantic import BaseModel, ValidationError

    from trace_core.mcp.errors import map_error

    class Args(BaseModel):
        limit: int

    with pytest.raises(ValidationError) as caught:
        Args.model_validate({"limit": "not-a-number"})
    mapped = map_error(caught.value, "cid")
    assert mapped["code"] == "VALIDATION"
    assert "limit" in mapped["message"]
