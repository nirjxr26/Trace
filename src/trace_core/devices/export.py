"""Device observation and case-device link bundle producers."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from trace_core.bundles.registry import RecordSpec, register_producer, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.cases.domain import normalize_number
from trace_core.core.canonical import canonical_ts, coerce_utc_required
from trace_core.devices.exporter import _record_dict
from trace_core.devices.models import CaseDeviceModel, DeviceFingerprintModel

KIND_OBSERVATION = "device_observation"
KIND_LINK = "device_link"


def _parse(payload: dict[str, Any]) -> dict[str, Any]:
    return payload


def _node_subquery(case_number: str) -> Select[tuple[str]]:
    return select(CaseDeviceModel.node).where(CaseDeviceModel.case_number == normalize_number(case_number))


def _observation_statement(query: BundleQuery) -> Select[tuple[DeviceFingerprintModel]]:
    stmt = select(DeviceFingerprintModel)
    if query.case_number:
        stmt = stmt.where(DeviceFingerprintModel.node.in_(_node_subquery(query.case_number)))
    if query.device_serial:
        stmt = stmt.where(DeviceFingerprintModel.serial == query.device_serial)
    if query.since is not None:
        stmt = stmt.where(DeviceFingerprintModel.inspected_at >= query.since)
    if query.until is not None:
        stmt = stmt.where(DeviceFingerprintModel.inspected_at <= query.until)
    return stmt.order_by(DeviceFingerprintModel.inspected_at.asc(), DeviceFingerprintModel.id.asc())


def _link_statement(query: BundleQuery) -> Select[tuple[CaseDeviceModel]]:
    stmt = select(CaseDeviceModel)
    if query.case_number:
        stmt = stmt.where(CaseDeviceModel.case_number == normalize_number(query.case_number))
    if query.device_serial:
        stmt = stmt.where(CaseDeviceModel.node == query.device_serial)
    if query.since is not None:
        stmt = stmt.where(CaseDeviceModel.linked_at >= query.since)
    if query.until is not None:
        stmt = stmt.where(CaseDeviceModel.linked_at <= query.until)
    return stmt.order_by(CaseDeviceModel.linked_at.asc(), CaseDeviceModel.node.asc(), CaseDeviceModel.id.asc())


def _link_payload(row: CaseDeviceModel) -> dict[str, Any]:
    return {
        "case_number": row.case_number,
        "node": row.node,
        "serial": row.serial,
        "label": row.label,
        "linked_at": canonical_ts(coerce_utc_required(row.linked_at)),
        "linked_by": row.linked_by,
    }


def produce_device_observations(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_observation_statement(query)).yield_per(500):
        payload = _record_dict(row)
        payload["inspected_at"] = canonical_ts(coerce_utc_required(row.inspected_at))
        yield payload


def produce_device_links(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_link_statement(query)).yield_per(500):
        yield _link_payload(row)


register_record(RecordSpec(kind=KIND_OBSERVATION, version=1, parse=_parse))
register_producer(KIND_OBSERVATION, produce_device_observations)
register_record(RecordSpec(kind=KIND_LINK, version=1, parse=_parse))
register_producer(KIND_LINK, produce_device_links)
