"""Unit tests for the bundle export service and sealed containers."""

import csv
import json
import uuid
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
from trace_core.core.canonical import canonical_json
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


def _chained_records() -> tuple[dict[str, object], ...]:
    return (
        {"seq": 1, "prev_chain": "0" * 64, "chain_hash": "a" * 64},
        {"seq": 2, "prev_chain": "a" * 64, "chain_hash": "b" * 64},
    )


def _write_chained(
    directory: Path,
    records: tuple[dict[str, object], ...],
    *,
    query: BundleQuery | None = None,
    ledger_tip: tuple[int, str | None] | None = None,
    name: str = "chained.trcb",
) -> Path:
    path = directory / name
    writer = BundleWriter(path, "audit-full", query, ledger_tip=ledger_tip)
    with writer:
        for payload in records:
            writer.add(KIND, payload)
    writer.close()
    return path


def _signed_anchor(directory: Path, payload: dict[str, object], name: str = "anchor.json") -> Path:
    from trace_core.audit.signing import sign_bytes

    key_id, signature = sign_bytes(canonical_json(payload))
    path = directory / name
    path.write_text(json.dumps({**payload, "key_id": key_id, "signature": signature}), encoding="utf-8")
    return path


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


def test_export_resolves_the_global_manager(
    session_manager: DatabaseSessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService
    from trace_core.core.database import session as session_mod

    monkeypatch.setattr(session_mod, "db_manager", session_manager)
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


def test_listing_opens_each_export_once(
    tmp_path: Path, temp_storage_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = temp_storage_root / "exports"
    root.mkdir()
    for name in ("a.trcb", "b.trcb", "notes.txt"):
        (root / name).write_bytes(b"plain")
    real_open = Path.open
    opened: list[str] = []

    def counting(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self.parent == root:
            opened.append(self.name)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting)

    service.list_bundles()

    assert sorted(opened) == ["a.trcb", "b.trcb", "notes.txt"]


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


def test_anchor_matches_the_bundled_record(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _write_chained(tmp_path, _chained_records())
    anchor = _signed_anchor(tmp_path, {"last_seq": 1, "last_chain": "a" * 64})
    with BundleReader(path) as reader:
        verdict = reader.verify()
        assert verdict.ok, verdict.first_problem
        result = service._apply_anchor(anchor, verdict, reader)
    assert result.ok, result.first_problem


def test_anchor_for_a_missing_record_is_refused(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    records = (
        {"seq": 1, "prev_chain": "0" * 64, "chain_hash": "a" * 64},
        {"seq": 3, "prev_chain": "a" * 64, "chain_hash": "b" * 64},
    )
    path = _write_chained(tmp_path, records)
    anchor = _signed_anchor(tmp_path, {"last_seq": 2, "last_chain": "c" * 64})
    with BundleReader(path) as reader:
        verdict = reader.verify()
        assert verdict.ok, verdict.first_problem
        result = service._apply_anchor(anchor, verdict, reader)
    assert not result.ok
    assert result.first_problem is not None
    assert "does not contain" in result.first_problem


def test_anchor_for_a_changed_record_is_refused(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _write_chained(tmp_path, _chained_records())
    anchor = _signed_anchor(tmp_path, {"last_seq": 1, "last_chain": "f" * 64})
    with BundleReader(path) as reader:
        verdict = reader.verify()
        assert verdict.ok, verdict.first_problem
        result = service._apply_anchor(anchor, verdict, reader)
    assert not result.ok
    assert result.first_problem is not None
    assert "no longer matches" in result.first_problem


def test_anchor_signed_with_the_shipped_default_key_is_refused(
    tmp_path: Path, registry: dict[str, RecordSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_chained(tmp_path, _chained_records())
    anchor = _signed_anchor(tmp_path, {"last_seq": 1, "last_chain": "a" * 64})
    with BundleReader(path) as reader:
        verdict = reader.verify()
        assert verdict.ok, verdict.first_problem
        monkeypatch.setattr("trace_core.audit.signing.is_default_key", lambda: True)
        result = service._apply_anchor(anchor, verdict, reader)
    assert not result.ok
    assert result.first_problem is not None
    assert "development key" in result.first_problem


def test_anchor_uses_the_footer_tip_for_subset_bundles(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _write_chained(
        tmp_path,
        _chained_records(),
        query=BundleQuery(action="CASE_CREATED"),
        ledger_tip=(9, "f" * 64),
    )
    anchor = _signed_anchor(tmp_path, {"last_seq": 5, "last_chain": "e" * 64})
    with BundleReader(path) as reader:
        verdict = reader.verify()
        assert verdict.ok, verdict.first_problem
        assert verdict.subset
        result = service._apply_anchor(anchor, verdict, reader)
    assert not result.ok
    assert result.first_problem is not None
    assert "stops at 2" in result.first_problem


def _rendered_stub() -> Any:
    def _rows(session: Any, query: Any) -> Iterator[dict[str, Any]]:
        yield {"seq": 1, "action": "CASE_CREATED"}
        yield {"seq": 2, "action": "CASE_UPDATED", "extra": "x"}

    return _rows


def test_rendered_exports_stream_kind_and_version_rows(
    session_manager: DatabaseSessionManager,
    tmp_path: Path,
    registry: dict[str, RecordSpec],
    producers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "_PRODUCER_MODULES", ())
    calls = []

    def counted(session: Any, query: Any) -> Iterator[dict[str, Any]]:
        calls.append(1)
        yield from _rendered_stub()(session, query)

    register_producer(KIND, counted)
    outputs: dict[str, str] = {}
    for fmt in ("jsonl", "json", "csv", "html"):
        out = tmp_path / f"rendered.{fmt}"
        receipt = service.export_bundle(
            session_manager, service.ExportRequest(profile="audit-full", format=fmt, out=out)
        )
        assert receipt.records == {"system": 1, KIND: 2}
        assert (receipt.first_seq, receipt.last_seq) == (1, 2)
        outputs[fmt] = out.read_text(encoding="utf-8")

    jsonl_rows = [json.loads(line) for line in outputs["jsonl"].splitlines()]
    assert [row["kind"] for row in jsonl_rows] == ["system", KIND, KIND]
    assert [row["v"] for row in jsonl_rows] == [1, 1, 1]
    assert [row.get("seq") for row in jsonl_rows[1:]] == [1, 2]

    json_rows = json.loads(outputs["json"])
    assert [row["kind"] for row in json_rows] == ["system", KIND, KIND]

    csv_rows = list(csv.reader(outputs["csv"].splitlines()))
    assert csv_rows[0][:2] == ["kind", "v"]
    kind_index = csv_rows[0].index("kind")
    assert [row[kind_index] for row in csv_rows[1:]] == ["system", KIND, KIND]
    assert "extra" in csv_rows[0]

    assert f"<h2>{KIND} (v1)</h2>" in outputs["html"]
    assert "<th>extra</th>" in outputs["html"]
    assert len(calls) == len(outputs)


def test_bundle_embeds_manifest_and_image_attachments(
    session_manager: DatabaseSessionManager,
    tmp_path: Path,
    temp_storage_root: Path,
) -> None:
    from trace_core.core.clock import now_utc
    from trace_core.imaging.domain import ImagingState
    from trace_core.imaging.models import ImagingOperationModel

    operation_id = uuid.uuid4()
    manifest_relpath = f"cases/2026-CR-0001/imaging/{operation_id}/manifest.json"
    image_relpath = f"cases/2026-CR-0001/imaging/{operation_id}/image.raw"
    manifest_path = temp_storage_root / manifest_relpath
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps({"op": str(operation_id)}), encoding="utf-8")
    (temp_storage_root / image_relpath).write_bytes(b"image")
    with session_manager.session() as session:
        session.add(
            ImagingOperationModel(
                id=operation_id,
                case_id=uuid.uuid4(),
                case_number="2026-CR-0001",
                state=ImagingState.PREPARING.value,
                created_at=now_utc(),
                created_by="Ex",
                manifest_relpath=manifest_relpath,
                image_relpath=image_relpath,
            )
        )
        session.commit()

    out = tmp_path / "artifacts.trcb"
    receipt = service.export_bundle(
        session_manager, service.ExportRequest(profile="imaging-export", include_artifacts=True, out=out)
    )
    names = [attachment.name for attachment in receipt.attachments]
    assert names == [f"{operation_id}-manifest.json", f"{operation_id}-image.bin"]
    with BundleReader(out) as reader:
        embedded = [(attachment.name, b"".join(attachment.chunks())) for attachment in reader.iter_attachments()]
    assert [name for name, _ in embedded] == names
    assert embedded[0][1] == json.dumps({"op": str(operation_id)}).encode()
    assert embedded[1][1] == b"image"

    plain = tmp_path / "plain.trcb"
    plain_receipt = service.export_bundle(session_manager, service.ExportRequest(profile="imaging-export", out=plain))
    assert plain_receipt.attachments == ()
    assert plain_receipt.omitted_artifacts == tuple(names)
    with BundleReader(plain) as reader:
        assert reader.manifest is not None
        assert reader.manifest["attachments"] == []
        assert reader.header["subset"] is True


def test_decrypt_invalid_input_preserves_old_destination(tmp_path: Path) -> None:
    source = tmp_path / "bad.trcb"
    source.write_bytes(b"invalid data")
    target = tmp_path / "saved.trcb"
    target.write_bytes(b"original")
    with pytest.raises(BundleError):
        service.decrypt_bundle(source, out=target, force=True)
    assert target.read_bytes() == b"original"


def test_receipt_tip_reports_the_ledger_head_for_a_filtered_export(
    session_manager: DatabaseSessionManager, tmp_path: Path
) -> None:
    from trace_core.audit.repository import SqlAlchemyAuditRepository
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    cases = CaseService(session_manager)
    cases.create_case(CaseCreateDto(title="Tip", lead_examiner="Ex"))
    cases.create_case(CaseCreateDto(title="Later", lead_examiner="Ex"))
    with session_manager.session() as session:
        tip_seq, _ = SqlAlchemyAuditRepository(session).head()
    receipt = service.export_bundle(
        session_manager,
        service.ExportRequest(profile="audit-extract", query=BundleQuery(to_seq=1), out=tmp_path / "extract.trcb"),
    )
    assert tip_seq > 1
    assert receipt.last_seq == 1
    assert receipt.tip_seq == tip_seq


def test_rendered_receipt_tip_reports_the_ledger_head(session_manager: DatabaseSessionManager, tmp_path: Path) -> None:
    from trace_core.audit.repository import SqlAlchemyAuditRepository
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    cases = CaseService(session_manager)
    cases.create_case(CaseCreateDto(title="Tip", lead_examiner="Ex"))
    cases.create_case(CaseCreateDto(title="Later", lead_examiner="Ex"))
    with session_manager.session() as session:
        tip_seq, _ = SqlAlchemyAuditRepository(session).head()
    receipt = service.export_bundle(
        session_manager,
        service.ExportRequest(
            profile="audit-extract",
            format="jsonl",
            query=BundleQuery(to_seq=1),
            out=tmp_path / "extract.jsonl",
        ),
    )
    assert receipt.last_seq == 1
    assert receipt.tip_seq == tip_seq


def test_export_reports_a_missing_image_as_an_omitted_artifact(
    session_manager: DatabaseSessionManager,
    tmp_path: Path,
    registry: dict[str, RecordSpec],
    producers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "_PRODUCER_MODULES", ())
    register_record(RecordSpec(kind="imaging_operation", version=1, parse=lambda payload: payload))
    register_record(RecordSpec(kind="imaging_manifest", version=2, parse=lambda payload: payload))
    register_producer("imaging_operation", lambda session, query: iter([{"operation_id": "op-1"}]))
    register_producer(
        "imaging_manifest",
        lambda session, query: iter([{"operation_id": "op-1", "image_reason": "imaging artifact file is missing"}]),
    )
    receipt = service.export_bundle(
        session_manager,
        service.ExportRequest(
            profile="imaging-export", query=BundleQuery(case_number="2026-CR-0001"), out=tmp_path / "imaging.trcb"
        ),
    )
    assert receipt.omitted_artifacts == ("op-1-image.bin: imaging artifact file is missing",)
