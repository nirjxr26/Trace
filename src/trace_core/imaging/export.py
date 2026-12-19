"""Imaging operation and manifest bundle producers."""

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from stat import S_ISREG
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from trace_core.bundles.registry import RecordSpec, register_producer, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import ATTACHMENT_MAX_BYTES, RECORD_MAX_BYTES
from trace_core.cases.domain import normalize_number
from trace_core.core.canonical import canonical_json, canonical_ts, coerce_utc_required
from trace_core.core.fs import check_contained
from trace_core.core.settings import settings
from trace_core.imaging.models import ImagingOperationModel

KIND_OPERATION = "imaging_operation"
KIND_MANIFEST = "imaging_manifest"

ATTACHMENTS_KEY = "__attachments__"
MANIFEST_MEDIA_TYPE = "application/json"
IMAGE_MEDIA_TYPE = "application/octet-stream"


class ImagingOperationExportV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    case_id: str
    case_number: str
    state: str
    created_at: str
    created_by: str
    updated_at: str | None
    source_node: str | None
    source_kind: str | None
    source_serial: str | None
    source_model: str | None
    source_size_bytes: int | None
    source_protection: str | None
    source_adapter: str | None
    source_inspected_at: str | None
    expected_bytes: int | None
    copied_bytes: int | None
    acquisition_sha256: str | None
    readback_sha256: str | None
    image_relpath: str | None
    manifest_relpath: str | None
    failure_category: str | None
    blocker_mode: str
    started_at: str | None
    finished_at: str | None

    @classmethod
    def from_row(cls, row: ImagingOperationModel) -> "ImagingOperationExportV1":
        return cls(
            id=str(row.id),
            case_id=str(row.case_id),
            case_number=row.case_number,
            state=row.state,
            created_at=canonical_ts(coerce_utc_required(row.created_at)),
            created_by=row.created_by,
            updated_at=_ts(row.updated_at),
            source_node=row.source_node,
            source_kind=row.source_kind,
            source_serial=row.source_serial,
            source_model=row.source_model,
            source_size_bytes=row.source_size_bytes,
            source_protection=row.source_protection,
            source_adapter=row.source_adapter,
            source_inspected_at=_ts(row.source_inspected_at),
            expected_bytes=row.expected_bytes,
            copied_bytes=row.copied_bytes,
            acquisition_sha256=row.acquisition_sha256,
            readback_sha256=row.readback_sha256,
            image_relpath=row.image_relpath,
            manifest_relpath=row.manifest_relpath,
            failure_category=row.failure_category,
            blocker_mode=row.blocker_mode,
            started_at=_ts(row.started_at),
            finished_at=_ts(row.finished_at),
        )


def _ts(value: datetime | None) -> str | None:
    return canonical_ts(coerce_utc_required(value)) if value is not None else None


def _parse(payload: dict[str, Any]) -> dict[str, Any]:
    return payload


def _operation_statement(query: BundleQuery) -> Select[tuple[ImagingOperationModel]]:
    stmt = select(ImagingOperationModel)
    if query.case_number:
        stmt = stmt.where(ImagingOperationModel.case_number == normalize_number(query.case_number))
    if query.since is not None:
        stmt = stmt.where(ImagingOperationModel.created_at >= query.since)
    if query.until is not None:
        stmt = stmt.where(ImagingOperationModel.created_at <= query.until)
    return stmt.order_by(ImagingOperationModel.created_at.asc(), ImagingOperationModel.id.asc())


def _contained_file(root: Path, relpath: str | None, what: str) -> tuple[Path | None, str | None]:
    if not relpath:
        return None, None
    try:
        target = check_contained(root / relpath, root, what=what)
    except ValueError:
        return None, f"{what} path escapes the storage root"
    if not target.is_file():
        return None, f"{what} file is missing"
    return target, None


def _read_manifest(root: Path, relpath: str | None) -> tuple[dict[str, Any] | None, str | None, Path | None]:
    if not relpath:
        return None, "operation has no manifest path", None
    try:
        target = check_contained(root / relpath, root, what="imaging manifest")
    except ValueError:
        return None, "manifest path escapes the storage root", None
    try:
        info = target.stat()
    except OSError:
        return None, "manifest file is missing", None
    if not S_ISREG(info.st_mode):
        return None, "manifest is not a regular file", None
    if info.st_size > ATTACHMENT_MAX_BYTES:
        return None, "manifest exceeds attachment cap", None
    if info.st_size > RECORD_MAX_BYTES:
        return None, f"manifest is {info.st_size} bytes, over the {RECORD_MAX_BYTES} byte record cap", target
    try:
        target = check_contained(target, root, what="imaging manifest")
    except ValueError:
        return None, "manifest path escapes the storage root", None
    try:
        with target.open("rb") as handle:
            raw = handle.read(RECORD_MAX_BYTES + 1)
    except OSError:
        return None, "manifest is unreadable", None
    if len(raw) > RECORD_MAX_BYTES:
        return None, f"manifest is over the {RECORD_MAX_BYTES} byte record cap", None
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return None, "manifest is not valid JSON", None
    if not isinstance(data, dict):
        return None, "manifest is not a JSON object", None
    return data, None, target


def produce_imaging_operations(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_operation_statement(query)).yield_per(500):
        yield ImagingOperationExportV1.from_row(row).model_dump(mode="json")


def produce_imaging_manifests(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    root = Path(settings.storage_root)
    for row in session.scalars(_operation_statement(query)).yield_per(500):
        manifest, reason, manifest_path = _read_manifest(root, row.manifest_relpath)
        attachments: list[dict[str, str]] = []
        if manifest_path is not None:
            attachments.append(
                {
                    "name": f"{row.id}-manifest.json",
                    "media_type": MANIFEST_MEDIA_TYPE,
                    "path": str(manifest_path),
                }
            )
        image_path, image_reason = _contained_file(root, row.image_relpath, "imaging artifact")
        if row.state in {"VERIFYING", "ACQUIRING", "INTERRUPTED"}:
            image_path, image_reason = None, "publication incomplete"
        if image_path is not None and image_path.stat().st_size > ATTACHMENT_MAX_BYTES:
            image_path, image_reason = None, "exceeds attachment cap"
        if image_path is not None:
            attachments.append(
                {
                    "name": f"{row.id}-image.bin",
                    "media_type": IMAGE_MEDIA_TYPE,
                    "path": str(image_path),
                }
            )
        record: dict[str, Any] = {
            "operation_id": str(row.id),
            "manifest_relpath": row.manifest_relpath,
            "state": row.state,
            "blocker_mode": row.blocker_mode,
            "source_protection": row.source_protection,
            "damage_recorded": bool(manifest["bad_regions"])
            if manifest and isinstance(manifest.get("bad_regions"), list)
            else None,
            "manifest": manifest,
            "reason": reason,
        }
        if image_reason is not None:
            record["image_reason"] = image_reason
        if manifest is not None and len(canonical_json({"kind": KIND_MANIFEST, "v": 2, **record})) > RECORD_MAX_BYTES:
            record.update(manifest=None, reason="wrapped manifest exceeds record cap")
        if record["manifest"] is None and manifest_path is not None:
            record["manifest_attachment"] = f"{row.id}-manifest.json"
        if attachments:
            record[ATTACHMENTS_KEY] = attachments
        yield record


register_record(RecordSpec(kind=KIND_OPERATION, version=1, parse=_parse))
register_producer(KIND_OPERATION, produce_imaging_operations)
register_record(RecordSpec(kind=KIND_MANIFEST, version=2, parse=_parse))
register_producer(KIND_MANIFEST, produce_imaging_manifests)
