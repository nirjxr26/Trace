"""Device observation persistence [D3], [D29].

One repository contract plus its SQLAlchemy implementation, matching the
`CaseRepository` shape. Comparison semantics stay out of SQL so the resume guard
in Subpart 5 has one testable home in the service.
"""

import uuid
from collections.abc import Collection, Sequence
from typing import Literal, Protocol, cast
from uuid import UUID

from sqlalchemy import Select, delete, func, select
from sqlalchemy.orm import Session, aliased, load_only

from trace_core.core.canonical import canonical_json
from trace_core.core.database.repository import SqlAlchemyBaseRepository
from trace_core.core.domain import bound_actor
from trace_core.devices.domain import (
    CaseDeviceLink,
    DeviceFingerprint,
    DeviceInspection,
    DeviceInterface,
    GateCheck,
    ObservedDevice,
    ObservedSerial,
    ProtectionEvidence,
    StoredObservation,
    UnknownCause,
    WpVerdict,
)
from trace_core.devices.models import CaseDeviceModel, DeviceFingerprintModel
from trace_core.devices.synthetic import synthetic_serial_variants


class DeviceRepository(Protocol):
    def save_observation(self, inspection: DeviceInspection, actor: str, gate: GateCheck | None = None) -> None: ...

    def latest_for(self, serial: str) -> DeviceFingerprint | None: ...

    def history_for(self, serial: str, limit: int = 10) -> list[DeviceFingerprint]: ...

    def latest_observation(self, serial: str) -> StoredObservation | None:
        """The newest row for one identity, with its verdict and evidence intact."""
        ...

    def observation_history(self, serial: str, limit: int = 10) -> list[StoredObservation]:
        """Newest-first rows including the gate outcome of each."""
        ...

    def links_for_case(self, case_number: str, limit: int = 100) -> list[CaseDeviceLink]:
        """Every device filed under one case, newest first. Powers the case dossier."""
        ...

    def links_for_node(self, node: str) -> list[CaseDeviceLink]:
        """Every case a device is filed under. Works before any inspection exists."""
        ...

    def ambiguous_nodes(self, nodes: Collection[str]) -> set[str]: ...

    def observed_devices(self, nodes: Collection[str] | None = None) -> dict[str, ObservedDevice]:
        """What the newest observation recorded per node. Lets `device list` name a
        serial to `device history` and a dossier describe a device, neither of which
        should require the device to be attached now."""
        ...

    def add_link(self, link: CaseDeviceLink) -> None: ...

    def remove_link(self, case_number: str, node: str) -> bool: ...


class SqlAlchemyDeviceRepository(
    SqlAlchemyBaseRepository[DeviceFingerprintModel, DeviceFingerprint, UUID], DeviceRepository
):
    """Append-only observation store. No upsert: history is the point [D3]."""

    def __init__(self, session: Session):
        super().__init__(session, DeviceFingerprintModel)

    def _to_domain(self, model: DeviceFingerprintModel) -> DeviceFingerprint:
        return DeviceFingerprint(
            serial=ObservedSerial(value=model.serial),
            model=model.model,
            capacity_bytes=model.capacity_bytes,
            firmware=model.firmware,
            interface=DeviceInterface(model.interface),
            wwn=model.wwn,
            source=cast(Literal["os", "smartctl", "synthetic"], model.source),
        )

    def _to_observation(self, model: DeviceFingerprintModel) -> StoredObservation:
        """Rebuild the full stored row, gate outcome included.

        The verdict, cause and evidence columns were written by `save_observation` and
        read by nothing; `_to_domain` cannot carry them because `DeviceFingerprint` has no
        field for them. This is the one read path that keeps them.
        """
        return StoredObservation(
            node=model.node,
            fingerprint=self._to_domain(model),
            inspected_at=model.inspected_at,
            inspected_by=model.inspected_by,
            verdict=None if model.verdict is None else WpVerdict(model.verdict),
            unknown_cause=None if model.unknown_cause is None else UnknownCause(model.unknown_cause),
            evidence=_evidence_from_json(model.evidence),
        )

    def _to_model(self, entity: DeviceFingerprint) -> DeviceFingerprintModel:
        raise NotImplementedError("observations are written through save_observation, never constructed from an entity")

    def _update_model(self, model: DeviceFingerprintModel, entity: DeviceFingerprint) -> None:
        raise NotImplementedError("observations are append-only; a re-inspection appends a new row [D3]")

    def save_observation(
        self,
        inspection: DeviceInspection,
        actor: str,
        gate: GateCheck | None = None,
    ) -> None:
        fp = inspection.fingerprint
        self.session.add(
            DeviceFingerprintModel(
                id=uuid.uuid4(),
                node=inspection.device.node,
                serial=fp.serial.value,
                model=fp.model,
                capacity_bytes=fp.capacity_bytes,
                firmware=fp.firmware,
                interface=str(fp.interface),
                wwn=fp.wwn,
                source=fp.source,
                verdict=None if gate is None else str(gate.verdict),
                unknown_cause=None
                if gate is None or gate.evidence.unknown_cause is None
                else str(gate.evidence.unknown_cause),
                evidence=None if gate is None else canonical_json(gate.evidence.model_dump(mode="json")),
                inspected_at=inspection.inspected_at,
                inspected_by=bound_actor(actor),
            )
        )

    def _observations(self, serial: str, limit: int, *, full: bool = True) -> Select[tuple[DeviceFingerprintModel]]:
        """Newest-first rows for one identity. Single source for latest and history reads."""
        stmt = (
            select(DeviceFingerprintModel)
            .where(DeviceFingerprintModel.serial.in_(synthetic_serial_variants(serial)))
            .order_by(DeviceFingerprintModel.inspected_at.desc())
            .limit(max(limit, 0))
        )
        if not full:
            stmt = stmt.options(
                load_only(
                    DeviceFingerprintModel.serial,
                    DeviceFingerprintModel.model,
                    DeviceFingerprintModel.capacity_bytes,
                    DeviceFingerprintModel.firmware,
                    DeviceFingerprintModel.interface,
                    DeviceFingerprintModel.wwn,
                    DeviceFingerprintModel.source,
                )
            )
        return stmt

    def _newest(self, serial: str, *, full: bool = True) -> DeviceFingerprintModel | None:
        return self.session.scalars(self._observations(serial, 1, full=full)).first()

    def _history(self, serial: str, limit: int, *, full: bool = True) -> Sequence[DeviceFingerprintModel]:
        return self.session.scalars(self._observations(serial, limit, full=full)).all()

    def latest_for(self, serial: str) -> DeviceFingerprint | None:
        row = self._newest(serial, full=False)
        return None if row is None else self._to_domain(row)

    def history_for(self, serial: str, limit: int = 10) -> list[DeviceFingerprint]:
        return [self._to_domain(row) for row in self._history(serial, limit, full=False)]

    def latest_observation(self, serial: str) -> StoredObservation | None:
        row = self._newest(serial)
        return None if row is None else self._to_observation(row)

    def observation_history(self, serial: str, limit: int = 10) -> list[StoredObservation]:
        return [self._to_observation(row) for row in self._history(serial, limit)]

    def links_for_case(self, case_number: str, limit: int = 100) -> list[CaseDeviceLink]:
        if not case_number or limit <= 0:
            return []
        stmt = (
            select(CaseDeviceModel)
            .where(CaseDeviceModel.case_number == case_number)
            .order_by(CaseDeviceModel.linked_at.desc())
            .limit(limit)
        )
        return [_to_link(row) for row in self.session.scalars(stmt).all()]

    def links_for_node(self, node: str) -> list[CaseDeviceLink]:
        if not node:
            return []
        stmt = select(CaseDeviceModel).where(CaseDeviceModel.node == node).order_by(CaseDeviceModel.case_number)
        return [_to_link(row) for row in self.session.scalars(stmt).all()]

    def ambiguous_nodes(self, nodes: Collection[str]) -> set[str]:
        if not nodes:
            return set()
        stmt = (
            select(DeviceFingerprintModel.node)
            .where(DeviceFingerprintModel.node.in_(nodes))
            .group_by(DeviceFingerprintModel.node)
            .having(func.count(func.distinct(DeviceFingerprintModel.serial)) > 1)
        )
        return set(self.session.scalars(stmt))

    def observed_devices(self, nodes: Collection[str] | None = None) -> dict[str, ObservedDevice]:
        if nodes is not None and not nodes:
            return {}
        latest = aliased(DeviceFingerprintModel)
        node_query = select(DeviceFingerprintModel.node)
        if nodes is not None:
            node_query = node_query.where(DeviceFingerprintModel.node.in_(nodes))
        distinct_nodes = node_query.distinct().subquery()
        newest_id = (
            select(latest.id)
            .where(latest.node == distinct_nodes.c.node)
            .order_by(latest.inspected_at.desc(), latest.id.asc())
            .limit(1)
            .correlate(distinct_nodes)
            .scalar_subquery()
        )
        stmt = (
            select(
                DeviceFingerprintModel.node,
                DeviceFingerprintModel.serial,
                DeviceFingerprintModel.model,
                DeviceFingerprintModel.capacity_bytes,
            )
            .join(distinct_nodes, DeviceFingerprintModel.node == distinct_nodes.c.node)
            .where(DeviceFingerprintModel.id == newest_id)
            .order_by(DeviceFingerprintModel.node)
        )
        return {
            node: ObservedDevice(serial, model, capacity_bytes)
            for node, serial, model, capacity_bytes in self.session.execute(stmt).all()
        }

    def add_link(self, link: CaseDeviceLink) -> None:
        self.session.add(
            CaseDeviceModel(
                id=uuid.uuid4(),
                case_number=link.case_number,
                node=link.node,
                serial=link.serial,
                label=link.label,
                linked_at=link.linked_at,
                linked_by=bound_actor(link.linked_by),
            )
        )

    def remove_link(self, case_number: str, node: str) -> bool:
        result = self.session.execute(
            delete(CaseDeviceModel).where(CaseDeviceModel.case_number == case_number, CaseDeviceModel.node == node)
        )
        return bool(getattr(result, "rowcount", 0))


def _to_link(row: CaseDeviceModel) -> CaseDeviceLink:
    return CaseDeviceLink(
        case_number=row.case_number,
        node=row.node,
        serial=row.serial,
        label=row.label,
        linked_at=row.linked_at,
        linked_by=row.linked_by,
    )


def _evidence_from_json(raw: str | None) -> ProtectionEvidence | None:
    """Parse a stored evidence payload back into the value object.

    Returns None for anything unparseable rather than raising: a row written by an older
    adapter, or truncated, must not make the whole history unreadable.
    """
    if not raw:
        return None
    try:
        return ProtectionEvidence.model_validate_json(raw)
    except ValueError:
        return None
