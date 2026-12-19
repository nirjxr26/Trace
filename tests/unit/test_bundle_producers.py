"""Unit tests for the bundle record producers."""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
from sqlalchemy.orm import Session

from trace_core.audit.domain import AuditAction
from trace_core.audit.dto import AuditEventDto
from trace_core.audit.export import produce_audit_events
from trace_core.audit.repository import SqlAlchemyAuditRepository
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import RECORD_MAX_BYTES
from trace_core.cases.dto import CaseCreateDto, CaseResponseDto
from trace_core.cases.export import CaseExportV1, produce_case_devices, produce_cases
from trace_core.cases.service import CaseService
from trace_core.core.canonical import canonical_ts
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.devices.export import produce_device_links, produce_device_observations
from trace_core.devices.models import CaseDeviceModel, DeviceFingerprintModel
from trace_core.imaging.domain import ImagingOperation, ImagingState
from trace_core.imaging.export import (
    ATTACHMENTS_KEY,
    ImagingOperationExportV1,
    produce_imaging_manifests,
    produce_imaging_operations,
)
from trace_core.imaging.models import ImagingOperationModel

pytestmark = pytest.mark.unit

CASE_A = "2026-CR-0001"
CASE_B = "2026-CR-0002"
NODE_A = "/dev/sda"
NODE_B = "/dev/sdb"
BASE = datetime(2026, 1, 1, tzinfo=UTC)

AUDIT_EXPORT_KEYS = [
    "seq",
    "ts",
    "action",
    "actor",
    "subject_case_number",
    "subject_case_id",
    "subject_device_serial",
    "payload_json",
    "payload_hash",
    "prev_chain",
    "chain_hash",
    "key_id",
    "signature",
]


class Seed(NamedTuple):
    session: Session
    case_a: CaseResponseDto
    case_b: CaseResponseDto
    audit_a: AuditEventDto
    audit_b: AuditEventDto
    audit_c: AuditEventDto
    operation_a1: uuid.UUID
    operation_a2: uuid.UUID
    operation_b: uuid.UUID
    manifest_relpath: str


def _observation(node: str, serial: str, inspected_at: datetime, case_number: str | None) -> DeviceFingerprintModel:
    return DeviceFingerprintModel(
        node=node,
        serial=serial,
        model="Disk",
        capacity_bytes=1024,
        interface="USB",
        source="os",
        inspected_at=inspected_at,
        inspected_by="Ex",
        case_number=case_number,
    )


def _operation(
    case_id: uuid.UUID, case_number: str, created_at: datetime, manifest_relpath: str | None
) -> ImagingOperationModel:
    return ImagingOperationModel(
        id=uuid.uuid4(),
        case_id=case_id,
        case_number=case_number,
        state=ImagingState.PREPARING.value,
        created_at=created_at,
        created_by="Ex",
        manifest_relpath=manifest_relpath,
    )


@pytest.fixture(autouse=True)
def _tick_clock() -> Iterator[None]:
    from trace_core.core.clock import reset_clock, set_clock

    class _TickClock:
        def __init__(self) -> None:
            self.current = datetime(2026, 1, 1, tzinfo=UTC)

        def now(self) -> datetime:
            self.current += timedelta(seconds=1)
            return self.current

    set_clock(_TickClock())
    try:
        yield
    finally:
        reset_clock()


@pytest.fixture
def seed(session_manager: DatabaseSessionManager, temp_storage_root: Path) -> Iterator[Seed]:
    service = CaseService(session_manager)
    case_a = service.create_case(CaseCreateDto(number=CASE_A, title="Case A", lead_examiner="Ex A"))
    case_b = service.create_case(CaseCreateDto(number=CASE_B, title="Case B", lead_examiner="Ex B"))

    operation_a1 = _operation(case_a.id, CASE_A, BASE + timedelta(hours=2), None)
    operation_a2 = _operation(case_a.id, CASE_A, BASE, None)
    operation_b = _operation(case_b.id, CASE_B, BASE + timedelta(hours=1), None)
    operation_a1.manifest_relpath = f"cases/{CASE_A}/imaging/{operation_a1.id}/manifest.json"
    operation_a1.image_relpath = f"cases/{CASE_A}/imaging/{operation_a1.id}/image.raw"
    operation_a2.manifest_relpath = f"cases/{CASE_A}/imaging/{operation_a2.id}/missing.json"
    manifest_path = temp_storage_root / operation_a1.manifest_relpath
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({"operation": str(operation_a1.id)}), encoding="utf-8")
    (temp_storage_root / operation_a1.image_relpath).write_bytes(b"image-bytes")

    with session_manager.session() as session:
        repository = SqlAlchemyAuditRepository(session)
        audit_a = repository.append(
            AuditAction.DEVICE_INSPECTED,
            "Alice",
            CASE_A,
            case_a.id,
            {"n": 1},
            subject_type="device",
            subject_device_serial="SER-A",
        )
        audit_b = repository.append(
            AuditAction.IMAGING_STARTED,
            "Bob",
            CASE_B,
            case_b.id,
            {"n": 2},
            subject_type="case",
        )
        audit_c = repository.append(
            AuditAction.DEVICE_INSPECTED,
            "Alice",
            CASE_A,
            case_a.id,
            {"n": 3},
            subject_type="device",
            subject_device_serial="SER-B",
        )
        session.add_all(
            [
                CaseDeviceModel(
                    case_number=CASE_A,
                    node=NODE_A,
                    serial="SER-A",
                    label="Disk A",
                    linked_at=BASE,
                    linked_by="Ex",
                ),
                CaseDeviceModel(
                    case_number=CASE_B,
                    node=NODE_B,
                    serial="SER-B",
                    label="Disk B",
                    linked_at=BASE + timedelta(minutes=1),
                    linked_by="Ex",
                ),
                _observation(NODE_A, "SER-A", BASE + timedelta(hours=3), CASE_A),
                _observation(NODE_A, "SER-A", BASE + timedelta(hours=2), CASE_A),
                _observation(NODE_B, "SER-B", BASE + timedelta(hours=1), None),
                operation_a1,
                operation_a2,
                operation_b,
            ]
        )
        session.commit()
        yield Seed(
            session=session,
            case_a=case_a,
            case_b=case_b,
            audit_a=audit_a,
            audit_b=audit_b,
            audit_c=audit_c,
            operation_a1=operation_a1.id,
            operation_a2=operation_a2.id,
            operation_b=operation_b.id,
            manifest_relpath=operation_a1.manifest_relpath or "",
        )


def test_audit_payload_matches_the_legacy_export_shape(seed: Seed) -> None:
    records = list(produce_audit_events(seed.session, BundleQuery()))
    assert [record["seq"] for record in records] == sorted(record["seq"] for record in records)
    first = records[0]
    assert list(first) == AUDIT_EXPORT_KEYS
    assert first["ts"].endswith("Z")
    matched = next(record for record in records if record["seq"] == seed.audit_a.seq)
    assert matched["subject_case_id"] == str(seed.case_a.id)
    assert matched["action"] == AuditAction.DEVICE_INSPECTED.value
    assert matched["subject_device_serial"] == "SER-A"


def test_audit_filters(seed: Seed) -> None:
    by_case = list(produce_audit_events(seed.session, BundleQuery(case_number=CASE_A.lower())))
    assert by_case
    assert {record["subject_case_number"] for record in by_case} == {CASE_A}

    by_action = list(produce_audit_events(seed.session, BundleQuery(action=AuditAction.DEVICE_INSPECTED.value)))
    assert [record["seq"] for record in by_action] == [seed.audit_a.seq, seed.audit_c.seq]

    by_actor = list(produce_audit_events(seed.session, BundleQuery(actor="Alice")))
    assert [record["seq"] for record in by_actor] == [seed.audit_a.seq, seed.audit_c.seq]

    by_device = list(produce_audit_events(seed.session, BundleQuery(device_serial="SER-B")))
    assert [record["seq"] for record in by_device] == [seed.audit_c.seq]

    by_seq = list(produce_audit_events(seed.session, BundleQuery(from_seq=seed.audit_b.seq, to_seq=seed.audit_c.seq)))
    assert [record["seq"] for record in by_seq] == [seed.audit_b.seq, seed.audit_c.seq]


def test_device_observations_filter_by_case_link_and_serial_and_order_by_inspection(seed: Seed) -> None:
    rows = list(produce_device_observations(seed.session, BundleQuery(case_number=CASE_A)))
    assert [row["inspected_at"] for row in rows] == [
        canonical_ts(BASE + timedelta(hours=2)),
        canonical_ts(BASE + timedelta(hours=3)),
    ]
    assert {row["node"] for row in rows} == {NODE_A}

    by_serial = list(produce_device_observations(seed.session, BundleQuery(device_serial="SER-B")))
    assert [row["node"] for row in by_serial] == [NODE_B]

    combined = list(produce_device_observations(seed.session, BundleQuery(case_number=CASE_A, device_serial="SER-A")))
    assert len(combined) == 2
    assert set(combined[0]) == {
        "node",
        "serial",
        "model",
        "capacity_bytes",
        "firmware",
        "interface",
        "wwn",
        "source",
        "verdict",
        "unknown_cause",
        "inspected_at",
        "inspected_by",
    }


def test_device_links_filter_by_case_and_node(seed: Seed) -> None:
    by_case = list(produce_device_links(seed.session, BundleQuery(case_number=CASE_B.lower())))
    assert [row["node"] for row in by_case] == [NODE_B]
    assert list(by_case[0]) == ["case_number", "node", "serial", "label", "linked_at", "linked_by"]

    by_serial = list(produce_device_links(seed.session, BundleQuery(device_serial="SER-A")))
    assert [row["case_number"] for row in by_serial] == [CASE_A]
    seed.session.add(_observation(NODE_A, "OTHER", BASE, None))
    seed.session.flush()
    assert {row["serial"] for row in produce_device_observations(seed.session, BundleQuery(case_number=CASE_A))} == {
        "SER-A"
    }


def test_imaging_operations_filter_by_case_and_order_by_creation(seed: Seed) -> None:
    rows = list(produce_imaging_operations(seed.session, BundleQuery(case_number=CASE_A)))
    assert [row["id"] for row in rows] == [str(seed.operation_a2), str(seed.operation_a1)]
    assert set(rows[0]) == set(ImagingOperationExportV1.model_fields) == set(ImagingOperation.model_fields)
    assert rows[0]["state"] == ImagingState.PREPARING.value

    all_rows = list(produce_imaging_operations(seed.session, BundleQuery()))
    assert [row["id"] for row in all_rows] == [
        str(seed.operation_a2),
        str(seed.operation_b),
        str(seed.operation_a1),
    ]


def test_imaging_manifests_read_present_files_and_keep_missing_ones_as_null(seed: Seed) -> None:
    rows = {
        row["operation_id"]: row for row in produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A))
    }
    assert rows[str(seed.operation_a1)]["manifest_relpath"] == seed.manifest_relpath
    assert rows[str(seed.operation_a1)]["manifest"] == {"operation": str(seed.operation_a1)}
    assert rows[str(seed.operation_a1)]["reason"] is None
    assert rows[str(seed.operation_a2)]["manifest"] is None
    assert rows[str(seed.operation_a2)]["reason"] == "manifest file is missing"

    all_rows = {row["operation_id"]: row for row in produce_imaging_manifests(seed.session, BundleQuery())}
    assert all_rows[str(seed.operation_b)]["manifest"] is None
    assert all_rows[str(seed.operation_b)]["manifest_relpath"] is None
    assert all_rows[str(seed.operation_b)]["reason"] == "operation has no manifest path"


def test_cases_filter_by_number_and_use_the_export_dto_shape(seed: Seed) -> None:
    rows = list(produce_cases(seed.session, BundleQuery(case_number=CASE_A.lower())))
    assert [row["number"] for row in rows] == [CASE_A]
    assert set(rows[0]) == set(CaseExportV1.model_fields) == set(CaseResponseDto.model_fields)
    assert rows[0]["id"] == str(seed.case_a.id)
    assert rows[0]["status"] == seed.case_a.status.value

    all_rows = list(produce_cases(seed.session, BundleQuery()))
    assert {row["number"] for row in all_rows} == {CASE_A, CASE_B}


def test_time_range_filters_are_inclusive(seed: Seed) -> None:
    observations = list(
        produce_device_observations(
            seed.session, BundleQuery(since=BASE + timedelta(hours=2), until=BASE + timedelta(hours=2))
        )
    )
    assert [row["inspected_at"] for row in observations] == [canonical_ts(BASE + timedelta(hours=2))]

    links = list(produce_device_links(seed.session, BundleQuery(until=BASE)))
    assert [row["case_number"] for row in links] == [CASE_A]

    operations = list(produce_imaging_operations(seed.session, BundleQuery(since=BASE + timedelta(hours=1))))
    assert [row["id"] for row in operations] == [str(seed.operation_b), str(seed.operation_a1)]

    manifests = list(
        produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A, since=BASE + timedelta(hours=1)))
    )
    assert [row["operation_id"] for row in manifests] == [str(seed.operation_a1)]

    audit = list(produce_audit_events(seed.session, BundleQuery(since=seed.audit_a.ts, until=seed.audit_b.ts)))
    assert [record["seq"] for record in audit] == [seed.audit_a.seq, seed.audit_b.seq]


def test_case_devices_filter_by_case(seed: Seed) -> None:
    rows = list(produce_case_devices(seed.session, BundleQuery(case_number=CASE_A)))
    assert [row["node"] for row in rows] == [NODE_A]
    assert rows[0]["serial"] == "SER-A"

    all_rows = list(produce_case_devices(seed.session, BundleQuery()))
    assert [row["case_number"] for row in all_rows] == [CASE_A, CASE_B]


def test_manifest_over_the_record_cap_is_refused_with_a_reason(seed: Seed, temp_storage_root: Path) -> None:
    manifest_path = temp_storage_root / seed.manifest_relpath
    with manifest_path.open("wb") as handle:
        handle.seek(RECORD_MAX_BYTES)
        handle.write(b" ")
    rows = {
        row["operation_id"]: row for row in produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A))
    }
    row = rows[str(seed.operation_a1)]
    assert row["manifest"] is None
    assert row["reason"] is not None
    assert "record cap" in row["reason"]
    assert row["manifest_attachment"] == row[ATTACHMENTS_KEY][0]["name"]


def test_manifest_parse_failure_records_a_reason(seed: Seed, temp_storage_root: Path) -> None:
    (temp_storage_root / seed.manifest_relpath).write_text("{not json", encoding="utf-8")
    rows = {
        row["operation_id"]: row for row in produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A))
    }
    row = rows[str(seed.operation_a1)]
    assert row["manifest"] is None
    assert row["reason"] == "manifest is not valid JSON"


def test_manifest_path_outside_the_storage_root_records_a_reason(seed: Seed, temp_storage_root: Path) -> None:
    (temp_storage_root.parent / "outside.json").write_text(json.dumps({"secret": True}), encoding="utf-8")
    operation = seed.session.get(ImagingOperationModel, seed.operation_a1)
    assert operation is not None
    operation.manifest_relpath = "../outside.json"
    seed.session.commit()
    rows = {
        row["operation_id"]: row for row in produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A))
    }
    row = rows[str(seed.operation_a1)]
    assert row["manifest"] is None
    assert row["reason"] == "manifest path escapes the storage root"


def test_manifest_attachments_are_contained_and_safely_named(seed: Seed, temp_storage_root: Path) -> None:
    rows = {
        row["operation_id"]: row for row in produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A))
    }
    entries = rows[str(seed.operation_a1)][ATTACHMENTS_KEY]
    assert [entry["name"] for entry in entries] == [
        f"{seed.operation_a1}-manifest.json",
        f"{seed.operation_a1}-image.bin",
    ]
    root = temp_storage_root.resolve()
    for entry in entries:
        assert Path(entry["path"]).resolve().is_relative_to(root)
        assert "/" not in entry["name"]
        assert "\\" not in entry["name"]


def test_device_observations_break_inspection_time_ties_by_id(seed: Seed) -> None:
    stamp = BASE + timedelta(hours=5)
    low = _observation(NODE_A, "TIE-LOW", stamp, CASE_A)
    low.id = uuid.UUID(int=2)
    high = _observation(NODE_A, "TIE-HIGH", stamp, CASE_A)
    high.id = uuid.UUID(int=1)
    seed.session.add_all([low, high])
    seed.session.commit()
    rows = list(produce_device_observations(seed.session, BundleQuery(case_number=CASE_A, since=stamp, until=stamp)))
    assert [row["serial"] for row in rows] == ["TIE-HIGH", "TIE-LOW"]


def test_producer_timestamps_are_canonical(seed: Seed) -> None:
    case_row = next(iter(produce_cases(seed.session, BundleQuery())))
    operation_row = next(iter(produce_imaging_operations(seed.session, BundleQuery())))
    observation_row = next(iter(produce_device_observations(seed.session, BundleQuery())))
    link_row = next(iter(produce_device_links(seed.session, BundleQuery())))
    audit_row = next(iter(produce_audit_events(seed.session, BundleQuery())))
    for value in (
        case_row["opened_at"],
        case_row["updated_at"],
        operation_row["created_at"],
        observation_row["inspected_at"],
        link_row["linked_at"],
        audit_row["ts"],
    ):
        assert value.endswith("Z")
        assert "+00:00" not in value


def test_record_versions_track_export_schema_changes() -> None:
    from trace_core.bundles.registry import REGISTRY

    assert REGISTRY["case"].version == 1
    assert REGISTRY["imaging_operation"].version == 1
    assert REGISTRY["imaging_manifest"].version == 2


def test_manifest_reports_a_missing_image_file(seed: Seed, temp_storage_root: Path) -> None:
    def rows() -> dict[str, dict]:
        return {
            item["operation_id"]: item
            for item in produce_imaging_manifests(seed.session, BundleQuery(case_number=CASE_A))
        }

    assert "image_reason" not in rows()[str(seed.operation_a1)]
    (temp_storage_root / f"cases/{CASE_A}/imaging/{seed.operation_a1}/image.raw").unlink()
    assert rows()[str(seed.operation_a1)]["image_reason"] == "imaging artifact file is missing"
