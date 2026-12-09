"""Bundle selection query and stable sequence digest."""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from trace_core.bundles.errors import BundleFormatError
from trace_core.core.canonical import canonical_ts, coerce_utc, is_naive


@dataclass(frozen=True)
class BundleQuery:
    case_number: str | None = None
    action: str | None = None
    actor: str | None = None
    device_serial: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    from_seq: int | None = None
    to_seq: int | None = None

    def normalize(self) -> "BundleQuery":
        return replace(self, since=_utc(self.since), until=_utc(self.until))

    def to_dict(self) -> dict[str, Any]:
        normalized = self.normalize()
        data: dict[str, Any] = {}
        for name in ("case_number", "action", "actor", "device_serial", "from_seq", "to_seq"):
            value = getattr(normalized, name)
            if value is not None:
                data[name] = value
        for name in ("since", "until"):
            value = getattr(normalized, name)
            if value is not None:
                data[name] = canonical_ts(value)
        return data

    def included_seq_digest(self, seqs: Iterable[int]) -> str:
        unique = sorted(set(seqs))
        raw = json.dumps(unique, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if is_naive(value):
        raise BundleFormatError("Bundle query datetimes must be timezone-aware")
    return coerce_utc(value)
