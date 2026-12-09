"""Unit tests for the bundle export service and sealed containers."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from trace_core.bundles import legacy, service
from trace_core.bundles.errors import BundleError, BundleUnsupportedError
from trace_core.bundles.reader import BundleReader
from trace_core.bundles.receipt import BundleReceipt
from trace_core.bundles.registry import PRODUCERS, REGISTRY, RecordSpec, register_producer, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import MAGIC
from trace_core.bundles.writer import BundleWriter
from trace_core.core import sealed_stream
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.errors import ValidationError
from trace_core.core.sealed import MIN_KDF_ITERATIONS

pytestmark = pytest.mark.unit

KIND = "audit_event"
PASSPHRASE = "correct horse battery staple"


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sealed_stream, "KDF_ITERATIONS", MIN_KDF_ITERATIONS)


@pytest.fixture
def registry() -> Iterator[dict[str, RecordSpec]]:
    saved = dict(REGISTRY)
    REGISTRY.clear()
    register_record(RecordSpec(kind=KIND, version=1, parse=lambda payload: payload))
    try:
        yield REGISTRY
    finally:
        REGISTRY.clear()
        REGISTRY.update(saved)


@pytest.fixture
def producers() -> Iterator[dict[str, Any]]:
    saved = dict(PRODUCERS)
    PRODUCERS.clear()
    try:
        yield PRODUCERS
    finally:
        PRODUCERS.clear()
        PRODUCERS.update(saved)


def _write_sealed(directory: Path, name: str = "sealed.trcb") -> tuple[Path, BundleReceipt]:
    target = directory / name
    writer = BundleWriter(target, "audit-full", passphrase=PASSPHRASE)
    with writer:
        writer.add(KIND, {"seq": 1, "chain": "a" * 64, "action": "CASE_CREATED"})
        writer.add(KIND, {"seq": 2, "chain": "b" * 64, "action": "CASE_UPDATED"})
    return target, writer.close()


def test_sealed_bundle_round_trip(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, receipt = _write_sealed(tmp_path)
    assert path.read_bytes().startswith(sealed_stream.MAGIC)
    assert not path.read_bytes().startswith(MAGIC)
    assert receipt.sealed is True
    assert receipt.kdf_iterations == MIN_KDF_ITERATIONS
    with BundleReader(path, PASSPHRASE) as reader:
        assert reader.sealed
        assert reader.kdf_iterations == MIN_KDF_ITERATIONS
        assert [record["seq"] for record in reader.iter_records()] == [1, 2]
        assert reader.verify().ok


def test_sealed_bundle_wrong_or_missing_passphrase(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_sealed(tmp_path)
    with pytest.raises(ValidationError, match="wrong passphrase or corrupted"):
        with BundleReader(path, "wrong"):
            pass
    with pytest.raises(BundleError, match="passphrase"):
        with BundleReader(path):
            pass


def test_export_bundle_with_stub_producer(
    session_manager: DatabaseSessionManager,
    tmp_path: Path,
    registry: dict[str, RecordSpec],
    producers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    CaseService(session_manager).create_case(CaseCreateDto(title="Stub", lead_examiner="Ex"))
    monkeypatch.setattr(service, "_PRODUCER_MODULES", ())
    register_producer(KIND, lambda session, query: iter([{"seq": 1, "action": "CASE_CREATED"}]))
    out = tmp_path / "export.trcb"
    receipt = service.export_bundle(session_manager, service.ExportRequest(profile="audit-full", out=out))
    assert receipt.records == {"system": 1, KIND: 1}
    assert receipt.sealed is False
    assert receipt.kdf_iterations is None
    with BundleReader(out) as reader:
        records = list(reader.iter_records())
        assert [record["kind"] for record in records] == ["system", KIND]
        system = records[0]
        assert system["protocol"] == "trace-bundle/2"
        assert system["database"].startswith("sqlite://")
        assert system["operator"]["name"]
        assert system["operator"]["host"]
        assert system["ledger_tip"]["last_seq"] == 1
        assert reader.verify().ok


def test_a_real_audit_bundle_verifies(session_manager: DatabaseSessionManager, tmp_path: Path) -> None:
    from trace_core.audit.repository import SqlAlchemyAuditRepository
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    CaseService(session_manager).create_case(CaseCreateDto(title="Real", lead_examiner="Ex"))
    out = tmp_path / "real.trcb"
    service.export_bundle(session_manager, service.ExportRequest(profile="audit-full", out=out))
    with BundleReader(out) as reader:
        verdict = reader.verify()
        with session_manager.session() as session:
            tip_seq, tip_chain = SqlAlchemyAuditRepository(session).head()
        assert reader.header["ledger_tip"] == {"last_seq": tip_seq, "last_chain": tip_chain}
    assert verdict.ok, verdict.first_problem


def test_a_non_seq_profile_bundle_verifies_against_the_ledger_tip(tmp_path: Path) -> None:
    tip = (7, "a" * 64)
    path = tmp_path / "devices.trcb"
    with BundleWriter(path, "device-export", ledger_tip=tip) as writer:
        writer.add("device_link", {"case_number": "2026-CR-0001", "node": "/dev/sda", "label": None})
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert verdict.ok, verdict.first_problem


def test_export_resolves_the_global_manager(session_manager: DatabaseSessionManager, tmp_path: Path) -> None:
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    CaseService(session_manager).create_case(CaseCreateDto(title="Global", lead_examiner="Ex"))
    out = tmp_path / "global.trcb"
    receipt = service.export_bundle(None, service.ExportRequest(profile="audit-full", out=out))
    assert receipt.records["audit_event"] >= 1
    assert service.verify_bundle(out).ok


def test_extract_requires_filters_and_rejects_unsupported(
    session_manager: DatabaseSessionManager,
    tmp_path: Path,
    registry: dict[str, RecordSpec],
    producers: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match="at least one filter"):
        service.export_bundle(
            session_manager,
            service.ExportRequest(profile="audit-extract", out=tmp_path / "extract.trcb"),
        )
    with pytest.raises(BundleUnsupportedError, match="does not support filters"):
        service.export_bundle(
            session_manager,
            service.ExportRequest(
                profile="audit-full",
                query=BundleQuery(case_number="2026-CR-0001"),
                out=tmp_path / "full.trcb",
            ),
        )


def test_legacy_jsonl_is_byte_stable(session_manager: DatabaseSessionManager, tmp_path: Path) -> None:
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    CaseService(session_manager).create_case(CaseCreateDto(title="Legacy", lead_examiner="Ex"))
    first = service.export_bundle(
        session_manager,
        service.ExportRequest(format="legacy", out=tmp_path / "first.jsonl"),
    )
    second = service.export_bundle(
        session_manager,
        service.ExportRequest(format="legacy", out=tmp_path / "second.jsonl"),
    )
    assert first.path.read_bytes() == second.path.read_bytes()
    assert first.records == {"audit_event": 1}
    with BundleReader(first.path) as reader:
        assert reader.verify().ok


def test_decrypt_refuses_overwrite(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_sealed(tmp_path)
    out = tmp_path / "plain.trcb"
    out.write_bytes(b"keep")
    with pytest.raises(ValidationError, match="overwrite"):
        service.decrypt_bundle(path, out=out, passphrase=PASSPHRASE)
    assert out.read_bytes() == b"keep"
    receipt = service.decrypt_bundle(path, out=out, passphrase=PASSPHRASE, force=True)
    assert receipt.sealed is True
    assert receipt.kdf_iterations == MIN_KDF_ITERATIONS
    with BundleReader(out) as reader:
        assert [record["seq"] for record in reader.iter_records()] == [1, 2]


def test_list_bundles(tmp_path: Path, registry: dict[str, RecordSpec], temp_storage_root: Path) -> None:
    root = temp_storage_root / "exports"
    root.mkdir()
    _write_sealed(root, "sealed.trcb")
    plain = root / "plain.trcb"
    with BundleWriter(plain, "audit-full") as writer:
        writer.add(KIND, {"seq": 1})
    (root / "notes.txt").write_text("not a bundle", encoding="utf-8")
    entries = {entry["name"]: entry for entry in service.list_bundles()}
    assert entries["sealed.trcb"]["sealed"] is True
    assert entries["plain.trcb"]["sealed"] is False
    assert entries["notes.txt"]["sealed"] is False
    assert all(set(entry) == {"name", "size", "sealed", "modified"} for entry in entries.values())


def test_legacy_json_envelope_still_detected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trace_core.audit import vault

    monkeypatch.setattr(vault, "KDF_ITERATIONS", MIN_KDF_ITERATIONS)

    header = {
        "spec": "trace-audit-v1",
        "canonicalization": "trace-canonical-json-v1",
        "hash_algo": "SHA-256",
        "last_seq": 1,
        "last_chain": "x" * 64,
        "key_id": "hmac-v1",
        "signature": "sig",
    }
    plain = (json.dumps(header) + "\n" + json.dumps({"seq": 1, "action": "CASE_CREATED"}) + "\n").encode()
    path = tmp_path / "envelope.sealed"
    path.write_bytes(vault.encrypt_bytes(plain, PASSPHRASE))
    with BundleReader(path, PASSPHRASE) as reader:
        kinds = [record["kind"] for record in reader.iter_records()]
    assert kinds == [legacy.LEGACY_AUDIT_HEADER, legacy.LEGACY_AUDIT_EVENT]
