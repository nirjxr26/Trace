"""Case and case-device bundle producers."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from trace_core.bundles.registry import RecordSpec, register_producer, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.cases.domain import normalize_number
from trace_core.cases.dto import CaseResponseDto
from trace_core.cases.models import CaseModel
from trace_core.core.canonical import canonical_ts, coerce_utc_required
from trace_core.devices.models import CaseDeviceModel

KIND_CASE = "case"
KIND_CASE_DEVICE = "case_device"


def _parse(payload: dict[str, Any]) -> dict[str, Any]:
    return payload


def _case_statement(query: BundleQuery) -> Select[tuple[CaseModel]]:
    stmt = select(CaseModel)
    if query.case_number:
        stmt = stmt.where(CaseModel.number == normalize_number(query.case_number))
    if query.since is not None:
        stmt = stmt.where(CaseModel.opened_at >= query.since)
    if query.until is not None:
        stmt = stmt.where(CaseModel.opened_at <= query.until)
    return stmt.order_by(CaseModel.opened_at.asc(), CaseModel.id.asc())


def _device_statement(query: BundleQuery) -> Select[tuple[CaseDeviceModel]]:
    stmt = select(CaseDeviceModel)
    if query.case_number:
        stmt = stmt.where(CaseDeviceModel.case_number == normalize_number(query.case_number))
    if query.since is not None:
        stmt = stmt.where(CaseDeviceModel.linked_at >= query.since)
    if query.until is not None:
        stmt = stmt.where(CaseDeviceModel.linked_at <= query.until)
    return stmt.order_by(CaseDeviceModel.linked_at.asc(), CaseDeviceModel.node.asc())


def _device_payload(row: CaseDeviceModel) -> dict[str, Any]:
    return {
        "case_number": row.case_number,
        "node": row.node,
        "serial": row.serial,
        "label": row.label,
        "linked_at": canonical_ts(coerce_utc_required(row.linked_at)),
        "linked_by": row.linked_by,
    }


def produce_cases(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_case_statement(query)).yield_per(500):
        yield CaseResponseDto.model_validate(row).model_dump(mode="json")


def produce_case_devices(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_device_statement(query)).yield_per(500):
        yield _device_payload(row)


register_record(RecordSpec(kind=KIND_CASE, version=1, parse=_parse))
register_producer(KIND_CASE, produce_cases)
register_record(RecordSpec(kind=KIND_CASE_DEVICE, version=1, parse=_parse))
register_producer(KIND_CASE_DEVICE, produce_case_devices)
