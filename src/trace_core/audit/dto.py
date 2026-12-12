"""Audit DTOs."""

from datetime import datetime
from uuid import UUID

from pydantic import Field

from trace_core.audit.domain import ACTION_TITLES, AuditAction
from trace_core.core.dto import BaseDto, BaseFilterDto

_SHA256_HEX_RE = r"^[0-9a-f]{64}$"


class AuditEventDto(BaseDto):
    seq: int
    ts: datetime
    action: AuditAction
    actor: str
    subject_type: str
    subject_case_number: str | None
    subject_case_id: UUID | None = None
    subject_device_serial: str | None = None
    payload_json: str
    # Lowercase-hex charset, not length alone: the verifier compares these with
    # case-sensitive hmac.compare_digest, so an uppercase value would fail as
    # "tampering" rather than as malformed input. This constraint used to live only
    # on AuditEvent, which nothing constructs, so it guarded no read path at all.
    payload_hash: str = Field(pattern=_SHA256_HEX_RE)
    prev_chain: str = Field(pattern=_SHA256_HEX_RE)
    chain_hash: str = Field(pattern=_SHA256_HEX_RE)
    key_id: str | None = None
    signature: str | None = None


class AuditEventSummaryDto(BaseDto):
    seq: int
    ts: datetime
    action: AuditAction
    actor: str
    subject_case_number: str | None


class AuditFilterDto(BaseFilterDto):
    case_number: str | None = None
    action: AuditAction | None = None
    actor: str | None = None
    device_serial: str | None = None
    before_seq: int | None = Field(default=None, ge=1)
    after_seq: int | None = Field(default=None, ge=1)


_OUTPUT_DESC = "Output table|json"

AUDIT_SHOW_FLAGS = [
    ("--seq", "Detailed 5W1H for seq"),
    ("--case", "Filter by case number"),
    ("--action", "Filter by action"),
    ("--actor", "Filter by actor"),
    ("--device", "Filter by device serial"),
    ("--search", "Search actor/action/case/device, or exact seq"),
    ("-q", "Search actor/action/case/device, or exact seq"),
    ("--output", _OUTPUT_DESC),
    ("-o", _OUTPUT_DESC),
    ("--limit", "Max rows"),
    ("--offset", "Offset"),
    ("--before-seq", "Keyset cursor: only events older than seq"),
    ("--after-seq", "Keyset cursor: only events newer than seq"),
]
AUDIT_VERIFY_FLAGS = [("--output", _OUTPUT_DESC), ("-o", _OUTPUT_DESC), ("--anchor", "Anchor JSON to check tail")]
AUDIT_EXPORT_FLAGS = [
    ("--out", "Output file"),
    ("--format", "jsonl only"),
    ("--force", "Overwrite existing bundle"),
    ("--encrypt", "Seal with a passphrase"),
]
AUDIT_DECRYPT_FLAGS = [("--in", "Sealed bundle"), ("--out", "Output file"), ("--force", "Overwrite existing file")]
ACTION_CHOICES = list(ACTION_TITLES.items())


class VerifyResultDto(BaseDto):
    is_valid: bool
    events_verified: int
    first_seq: int | None = None
    last_seq: int | None = None
    last_chain: str | None = None
    first_mismatch_seq: int | None = None
    mismatch_type: str | None = None
    expected_payload_hash: str | None = None
    actual_payload_hash: str | None = None
    expected_chain_hash: str | None = None
    actual_chain_hash: str | None = None
    expected_signature: str | None = None
    actual_signature: str | None = None
    sequence_gaps: list[int] = Field(default_factory=list)
