"""Unit tests for the export bundle container core."""

import hashlib
import json
import struct
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trace_core.audit.signing import verify_bytes
from trace_core.bundles import formats, legacy
from trace_core.bundles.errors import BundleFormatError
from trace_core.bundles.manifest import BundleManifest, manifest_sha256
from trace_core.bundles.reader import BundleReader
from trace_core.bundles.receipt import BundleReceipt
from trace_core.bundles.registry import REGISTRY, RecordSpec, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import CONTAINER_VERSION, MAGIC, RECORD_MAX_BYTES
from trace_core.bundles.writer import BundleWriter
from trace_core.core.canonical import canonical_json

pytestmark = pytest.mark.unit

KIND = "test/event"


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, RecordSpec]]:
    from trace_core.bundles.profiles import PROFILES

    saved = dict(REGISTRY)
    REGISTRY.clear()
    register_record(RecordSpec(kind=KIND, version=1, parse=lambda payload: payload))
    profile = PROFILES["audit-full"]
    monkeypatch.setitem(PROFILES, "audit-full", replace(profile, record_kinds=(*profile.record_kinds, KIND)))
    try:
        yield REGISTRY
    finally:
        REGISTRY.clear()
        REGISTRY.update(saved)


def _write_bundle(
    tmp_path: Path,
    records: tuple[dict[str, object], ...] = (),
    attachments: tuple[tuple[str, str, bytes], ...] = (),
    *,
    query: BundleQuery | None = None,
    gzip: bool = False,
    name: str = "sample.trcb",
) -> tuple[Path, BundleReceipt]:
    path = tmp_path / name
    writer = BundleWriter(path, "audit-full", query, gzip=gzip)
    with writer:
        for payload in records:
            writer.add(KIND, payload)
        from trace_core.core.settings import settings

        for attachment_name, media_type, data in attachments:
            source = Path(settings.storage_root) / f"source-{attachment_name}"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
            writer.add_attachment(attachment_name, media_type, source)
    return path, writer.close()


def _frame(value: object) -> bytes:
    raw = json.dumps(value).encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def test_round_trip_writes_reads_and_verifies(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, receipt = _write_bundle(
        tmp_path,
        records=(
            {"seq": 1, "chain": "a" * 64, "action": "CASE_CREATED"},
            {"seq": 2, "chain": "b" * 64, "action": "CASE_UPDATED"},
        ),
        attachments=(("evidence.bin", "application/octet-stream", b"payload-bytes"),),
    )
    assert path.exists()
    assert receipt.records == {KIND: 2}
    assert receipt.first_seq == 1
    assert receipt.last_seq == 2
    assert receipt.tip_seq == 2
    assert receipt.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    with BundleReader(path) as reader:
        assert reader.header["spec"] == "trace-bundle"
        assert reader.manifest is not None
        assert reader.manifest["records"] == [{"kind": KIND, "version": 1, "count": 2}]
        assert [record["action"] for record in reader.iter_records()] == ["CASE_CREATED", "CASE_UPDATED"]
        contents = [b"".join(attachment.chunks()) for attachment in reader.iter_attachments()]
        assert contents == [b"payload-bytes"]
        verdict = reader.verify()
    assert verdict.ok, verdict.first_problem


def test_gzip_round_trip(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(
        tmp_path,
        records=({"seq": 1, "action": "A"}, {"seq": 2, "action": "B"}),
        attachments=(("zipped.bin", "application/octet-stream", b"after-gzip"),),
        gzip=True,
    )
    with BundleReader(path) as reader:
        assert reader.header["compression"] == "gzip"
        assert [record["seq"] for record in reader.iter_records()] == [1, 2]
        assert [b"".join(attachment.chunks()) for attachment in reader.iter_attachments()] == [b"after-gzip"]
        assert reader.verify().ok


def test_header_manifest_and_footer_hashes_verify(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 7, "chain": "c" * 64},))
    with BundleReader(path) as reader:
        header = reader.header
        footer = reader.footer
        manifest = reader.manifest
        assert manifest is not None
        assert footer is not None
        assert header["manifest_sha256"] == manifest_sha256(BundleManifest.from_dict(manifest))
        for section in (header, footer):
            payload = {key: value for key, value in section.items() if key not in ("key_id", "signature")}
            assert verify_bytes(section["key_id"], canonical_json(payload), section["signature"])
        assert reader.verify().ok


def test_unknown_kind_fails_verify_unless_allowed(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 1},))
    REGISTRY.pop(KIND)
    with BundleReader(path) as reader:
        verdict = reader.verify()
        assert not verdict.ok
        assert verdict.unknown_kinds == (KIND,)
        assert verdict.first_problem is not None
        assert "Unknown record kind" in verdict.first_problem
        allowed = reader.verify(allow_unknown=True)
    assert allowed.ok, allowed.first_problem


def test_truncated_section_fails(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 1},))
    data = path.read_bytes()
    path.write_bytes(data[:-8])
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem is not None
    path.write_bytes(data[:12])
    with pytest.raises(BundleFormatError):
        with BundleReader(path):
            pass


def test_trailing_bytes_fail_verify(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 1},))
    path.write_bytes(path.read_bytes() + b"trailing")
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem == "Trailing bytes after footer"


def test_oversized_record_frame_refused(tmp_path: Path) -> None:
    header = {
        "spec": "trace-bundle",
        "container_version": CONTAINER_VERSION,
        "compression": "none",
        "profile": "audit-full",
        "profile_version": 1,
        "subset": False,
    }
    manifest = {"records": [{"kind": KIND, "version": 1, "count": 1}], "attachments": []}
    data = (
        MAGIC
        + bytes((CONTAINER_VERSION,))
        + _frame(header)
        + _frame(manifest)
        + struct.pack("<Q", RECORD_MAX_BYTES + 1)
    )
    path = tmp_path / "oversized.trcb"
    path.write_bytes(data)
    with BundleReader(path) as reader:
        with pytest.raises(BundleFormatError):
            list(reader.iter_records())


def test_attachment_hash_mismatch_fails_verify(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    blob = b"UNIQUE-ATTACHMENT-CONTENT"
    path, _receipt = _write_bundle(
        tmp_path,
        attachments=(("evidence.bin", "application/octet-stream", blob),),
    )
    data = path.read_bytes()
    index = data.index(blob)
    path.write_bytes(data[:index] + b"X" + data[index + 1 :])
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem is not None
    assert "hash mismatch" in verdict.first_problem


def test_registry_duplicate_kind_refused(registry: dict[str, RecordSpec]) -> None:
    with pytest.raises(BundleFormatError):
        register_record(RecordSpec(kind=KIND, version=2, parse=lambda payload: payload))


def test_selection_digest_is_stable_and_normalizes() -> None:
    query = BundleQuery()
    assert query.included_seq_digest([3, 1, 2, 1]) == query.included_seq_digest([1, 2, 3])
    assert query.included_seq_digest([1, 2, 3]) != query.included_seq_digest([1, 2, 4])
    assert len(query.included_seq_digest([])) == 64
    with pytest.raises(BundleFormatError):
        BundleQuery(since=datetime(2026, 1, 1)).normalize()
    normalized = BundleQuery(since=datetime(2026, 1, 1, tzinfo=UTC)).normalize()
    assert normalized.since is not None
    assert normalized.since.tzinfo is not None


def test_csv_prefixes_formula_cells() -> None:
    text = formats.render_csv([["=cmd()", "+1", "-1", "@user", "safe"]], ["a", "b", "c", "d", "e"])
    assert text.splitlines()[1] == "'=cmd(),'+1,'-1,'@user,safe"


def test_html_escapes_every_value() -> None:
    text = formats.render_html("<title>", [("<heading>", [{"<key>": "<script>alert(1)</script>"}])])
    assert "&lt;title&gt;" in text
    assert "&lt;heading&gt;" in text
    assert "&lt;script&gt;" in text
    assert "<script>" not in text


def test_legacy_audit_jsonl_reads_as_records(tmp_path: Path) -> None:
    header = {
        "spec": "trace-audit-v1",
        "canonicalization": "trace-canonical-json-v1",
        "hash_algo": "SHA-256",
        "last_seq": 2,
        "last_chain": "x" * 64,
        "key_id": "hmac-v1",
        "signature": "sig",
    }
    event = {"seq": 1, "action": "CASE_CREATED"}
    path = tmp_path / "audit.jsonl"
    path.write_text(json.dumps(header) + "\n" + json.dumps(event) + "\n", encoding="utf-8")
    with BundleReader(path) as reader:
        records = list(reader.iter_records())
        assert [record["kind"] for record in records] == [legacy.LEGACY_AUDIT_HEADER, legacy.LEGACY_AUDIT_EVENT]
        assert records[1]["action"] == "CASE_CREATED"
        assert reader.manifest is None
        assert reader.verify().ok


def test_legacy_devices_jsonl_reads_as_records(tmp_path: Path) -> None:
    path = tmp_path / "devices.jsonl"
    path.write_text(
        json.dumps({"spec": "devices/1", "records": 1}) + "\n" + json.dumps({"serial": "S1"}) + "\n",
        encoding="utf-8",
    )
    with BundleReader(path) as reader:
        kinds = [record["kind"] for record in reader.iter_records()]
    assert kinds == [legacy.LEGACY_DEVICE_HEADER, legacy.LEGACY_DEVICE_OBSERVATION]
