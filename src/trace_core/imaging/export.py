"""Imaging operation and manifest bundle producers."""

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from trace_core.bundles.registry import RecordSpec, register_producer, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.cases.domain import normalize_number
from trace_core.core.fs import read_json_record
from trace_core.core.settings import settings
from trace_core.imaging.domain import ImagingOperation
from trace_core.imaging.models import ImagingOperationModel

KIND_OPERATION = "imaging_operation"
KIND_MANIFEST = "imaging_manifest"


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


def produce_imaging_operations(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_operation_statement(query)).yield_per(500):
        operation = ImagingOperation.model_validate(row, from_attributes=True)
        yield operation.model_dump(mode="json")


def produce_imaging_manifests(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    root = Path(settings.storage_root)
    for row in session.scalars(_operation_statement(query)).yield_per(500):
        relpath = row.manifest_relpath
        manifest = read_json_record(root / relpath, root) if relpath else None
        yield {"operation_id": str(row.id), "manifest_relpath": relpath, "manifest": manifest}


register_record(RecordSpec(kind=KIND_OPERATION, version=1, parse=_parse))
register_producer(KIND_OPERATION, produce_imaging_operations)
register_record(RecordSpec(kind=KIND_MANIFEST, version=1, parse=_parse))
register_producer(KIND_MANIFEST, produce_imaging_manifests)
