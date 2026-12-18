"""Write receipts and verification verdicts."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class AttachmentReceipt:
    name: str
    media_type: str
    size: int
    sha256: str


@dataclass(frozen=True)
class BundleReceipt:
    path: Path
    profile: str
    format: str
    filters: dict[str, Any] | None
    records: dict[str, int]
    attachments: tuple[AttachmentReceipt, ...]
    first_seq: int | None
    last_seq: int | None
    tip_seq: int | None
    sha256: str
    key_id: str
    sealed: bool
    kdf_iterations: int | None
    elapsed_seconds: float
    omitted_artifacts: tuple[str, ...] = ()


@dataclass(frozen=True)
class BundleVerdict:
    ok: bool
    profile: str | None
    subset: bool
    records_checked: int
    first_problem: str | None = None
    key_problem: str | None = None
    unknown_kinds: tuple[str, ...] = ()
    attachments_checked: int = 0
