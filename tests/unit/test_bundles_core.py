"""Unit tests for the export bundle container core."""

import hashlib
import json
import os
import struct
from collections.abc import Generator, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from trace_core.audit.signing import sign_bytes, verify_bytes
from trace_core.bundles import formats, legacy
from trace_core.bundles.errors import BundleFormatError, BundleIntegrityError, BundleUnsupportedError
from trace_core.bundles.manifest import BundleManifest, manifest_sha256
from trace_core.bundles.reader import BundleAttachment, BundleReader, legacy_envelope
from trace_core.bundles.receipt import BundleReceipt
from trace_core.bundles.registry import REGISTRY, RecordSpec, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import CONTAINER_VERSION, MAGIC, RECORD_MAX_BYTES, SPEC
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


def _signed(section: dict[str, object]) -> dict[str, object]:
    unsigned = {key: value for key, value in section.items() if key not in ("key_id", "signature")}
    key_id, signature = sign_bytes(canonical_json(unsigned))
    return {**section, "key_id": key_id, "signature": signature}


def _raw_bundle(
    tmp_path: Path,
    records: tuple[dict[str, object], ...] = (),
    *,
    attachments: tuple[tuple[str, str, bytes], ...] = (),
    header_overrides: dict[str, object] | None = None,
    header_drop: tuple[str, ...] = (),
    manifest_overrides: dict[str, object] | None = None,
    manifest_drop: tuple[str, ...] = (),
    footer_overrides: dict[str, object] | None = None,
    footer_drop: tuple[str, ...] = (),
    name: str = "raw.trcb",
) -> Path:
    created = "2026-01-01T00:00:00Z"
    frames = [_frame(record) for record in records]
    counts: dict[str, int] = {}
    versions: dict[str, int] = {}
    for record in records:
        kind = str(record.get("kind", KIND))
        counts[kind] = counts.get(kind, 0) + 1
        version = record.get("v", 1)
        versions[kind] = version if isinstance(version, int) else 1
    seqs: list[int] = []
    last_chain: str | None = None
    for record in records:
        seq = record.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            seqs.append(seq)
            chain = record.get("chain_hash") or record.get("chain")
            if isinstance(chain, str):
                last_chain = chain
    manifest: dict[str, object] = {
        "profile": "audit-full",
        "profile_version": 1,
        "records": [{"kind": kind, "version": versions[kind], "count": count} for kind, count in counts.items()],
        "attachments": [{"name": name, "media_type": media_type} for name, media_type, _blob in attachments],
        "subset": False,
        "filters": None,
        "app_version": "test",
        "created_at": created,
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    for key in manifest_drop:
        manifest.pop(key, None)
    try:
        manifest_sha = manifest_sha256(BundleManifest.from_dict(manifest))
    except BundleFormatError:
        manifest_sha = "0" * 64
    header: dict[str, object] = {
        "spec": SPEC,
        "container_version": CONTAINER_VERSION,
        "profile": "audit-full",
        "profile_version": 1,
        "created_at": created,
        "tool_version": "test",
        "captured_at": created,
        "ledger_tip": {"last_seq": max(seqs), "last_chain": last_chain} if seqs else None,
        "filters": None,
        "subset": False,
        "compression": "none",
        "manifest_sha256": manifest_sha,
    }
    if header_overrides:
        header.update(header_overrides)
    for key in header_drop:
        header.pop(key, None)
    record_hasher = hashlib.sha256()
    for frame in frames:
        record_hasher.update(frame)
    footer: dict[str, object] = {
        "records": counts,
        "attachments": [
            {"name": name, "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}
            for name, _media_type, blob in attachments
        ],
        "records_sha256": record_hasher.hexdigest(),
        "first_seq": min(seqs) if seqs else None,
        "last_seq": max(seqs) if seqs else None,
        "last_chain": last_chain,
    }
    if footer_overrides:
        footer.update(footer_overrides)
    for key in footer_drop:
        footer.pop(key, None)
    data = MAGIC + bytes((CONTAINER_VERSION,)) + _frame(_signed(header)) + _frame(manifest)
    for frame in frames:
        data += frame
    for _name, _media_type, blob in attachments:
        data += struct.pack("<Q", len(blob)) + blob
    data += _frame(_signed(footer))
    path = tmp_path / name
    path.write_bytes(data)
    return path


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
        "profile": "audit-full",
        "profile_version": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "tool_version": "test",
        "captured_at": "2026-01-01T00:00:00Z",
        "ledger_tip": None,
        "filters": None,
        "subset": False,
        "compression": "none",
        "manifest_sha256": "0" * 64,
        "key_id": "hmac-v1",
        "signature": "0" * 64,
    }
    manifest = {
        "profile": "audit-full",
        "profile_version": 1,
        "records": [{"kind": KIND, "version": 1, "count": 1}],
        "attachments": [],
        "subset": False,
        "filters": None,
        "app_version": "test",
        "created_at": "2026-01-01T00:00:00Z",
    }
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
        "last_seq": 1,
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


def test_reader_refuses_a_file_whose_identity_changed(
    tmp_path: Path, registry: dict[str, RecordSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, _receipt = _write_bundle(
        tmp_path,
        records=({"seq": 1, "prev_chain": "0" * 64, "chain_hash": "a" * 64},),
        attachments=(("evidence.bin", "application/octet-stream", b"payload"),),
    )
    real_stat = os.stat

    def swapped(target: object, *args: object, **kwargs: object) -> object:
        info = real_stat(target, *args, **kwargs)  # type: ignore[arg-type]
        if isinstance(target, (str, Path)) and Path(target) == path:
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1)
        return info

    with BundleReader(path) as reader:
        with monkeypatch.context() as patched:
            patched.setattr(os, "stat", swapped)
            for access in (
                lambda: reader.header,
                lambda: list(reader.iter_records()),
                lambda: list(reader.iter_attachments()),
                lambda: reader.footer,
            ):
                with pytest.raises(BundleFormatError, match="identity"):
                    access()
        assert reader.verify().ok


def _chain_records() -> tuple[dict[str, object], ...]:
    return (
        {"seq": 1, "prev_chain": "0" * 64, "chain_hash": "a" * 64},
        {"seq": 2, "prev_chain": "a" * 64, "chain_hash": "b" * 64},
    )


def test_full_audit_chain_replay_accepts_a_linked_ledger(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(tmp_path, records=_chain_records())
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert verdict.ok, verdict.first_problem


@pytest.mark.parametrize(
    ("records", "message"),
    [
        (({"seq": 1, "prev_chain": "f" * 64, "chain_hash": "a" * 64},), "prev_chain"),
        (
            (
                {"seq": 1, "prev_chain": "0" * 64, "chain_hash": "a" * 64},
                {"seq": 2, "prev_chain": "0" * 64, "chain_hash": "b" * 64},
            ),
            "prev_chain",
        ),
    ],
)
def test_full_audit_chain_replay_refuses_broken_links(
    tmp_path: Path, registry: dict[str, RecordSpec], records: tuple[dict[str, object], ...], message: str
) -> None:
    path, _receipt = _write_bundle(tmp_path, records=records)
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem is not None
    assert message in verdict.first_problem


def test_full_audit_chain_replay_refuses_duplicate_sequences(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(
        tmp_path,
        records=(
            {"kind": KIND, "v": 1, "seq": 1, "prev_chain": "0" * 64, "chain_hash": "a" * 64},
            {"kind": KIND, "v": 1, "seq": 1, "prev_chain": "a" * 64, "chain_hash": "b" * 64},
        ),
    )
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem == "Record sequences are not strictly ascending"


def test_iter_attachments_verifies_the_hash_before_yielding(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    blob = b"UNIQUE-ATTACHMENT-CONTENT"
    path, _receipt = _write_bundle(
        tmp_path,
        attachments=(("evidence.bin", "application/octet-stream", blob),),
    )
    data = path.read_bytes()
    index = data.index(blob)
    path.write_bytes(data[:index] + b"X" + data[index + 1 :])
    with BundleReader(path) as reader:
        with pytest.raises(BundleIntegrityError, match="hash mismatch"):
            list(reader.iter_attachments())


def test_iter_attachments_verifies_the_size_before_yielding(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(
        tmp_path,
        attachments=(("evidence.bin", "application/octet-stream", b"payload"),),
        footer_overrides={
            "attachments": [{"name": "evidence.bin", "size": 99, "sha256": hashlib.sha256(b"payload").hexdigest()}]
        },
    )
    with BundleReader(path) as reader:
        with pytest.raises(BundleIntegrityError, match="size mismatch"):
            list(reader.iter_attachments())


def test_iter_attachments_cleans_up_on_early_exit(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(
        tmp_path,
        attachments=(
            ("one.bin", "application/octet-stream", b"a" * 10),
            ("two.bin", "application/octet-stream", b"b" * 10),
        ),
    )
    with BundleReader(path) as reader:
        stream = cast("Generator[BundleAttachment, None, None]", reader.iter_attachments())
        first = next(stream)
        next(first.chunks())
        stream.close()
        assert first._remaining == 0
        contents = [b"".join(attachment.chunks()) for attachment in reader.iter_attachments()]
        assert contents == [b"a" * 10, b"b" * 10]
        assert reader.verify().ok


def test_header_fields_are_required(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(tmp_path, header_drop=("tool_version",))
    with pytest.raises(BundleFormatError, match="Header fields"):
        with BundleReader(path):
            pass


def test_header_field_types_are_exact(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(tmp_path, header_overrides={"subset": "no"})
    with pytest.raises(BundleFormatError, match="subset must be a boolean"):
        with BundleReader(path):
            pass


def test_footer_fields_are_required(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(tmp_path, footer_drop=("first_seq",))
    with BundleReader(path) as reader:
        with pytest.raises(BundleFormatError, match="Footer fields"):
            reader.footer


def test_manifest_requires_the_spec_fields(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(tmp_path, manifest_drop=("app_version",))
    with pytest.raises(BundleFormatError, match="Manifest is missing"):
        with BundleReader(path):
            pass


def test_manifest_rejects_duplicate_record_kinds(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(
        tmp_path,
        manifest_overrides={
            "records": [
                {"kind": KIND, "version": 1, "count": 1},
                {"kind": KIND, "version": 1, "count": 1},
            ]
        },
    )
    with pytest.raises(BundleFormatError, match="duplicate record kind"):
        with BundleReader(path):
            pass


def test_manifest_rejects_duplicate_attachments(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(
        tmp_path,
        manifest_overrides={
            "attachments": [
                {"name": "same.bin", "media_type": "application/octet-stream"},
                {"name": "same.bin", "media_type": "application/octet-stream"},
            ]
        },
    )
    with pytest.raises(BundleFormatError, match="duplicate attachment"):
        with BundleReader(path):
            pass


@pytest.mark.parametrize(
    "entry",
    [
        {"kind": KIND, "version": -1, "count": 1},
        {"kind": KIND, "version": 1, "count": -1},
    ],
)
def test_manifest_rejects_negative_counts_and_versions(
    tmp_path: Path, registry: dict[str, RecordSpec], entry: dict[str, object]
) -> None:
    path = _raw_bundle(tmp_path, manifest_overrides={"records": [entry]})
    with pytest.raises(BundleFormatError):
        with BundleReader(path):
            pass


def test_iter_records_refuses_an_unknown_kind(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 1},))
    REGISTRY.pop(KIND)
    with BundleReader(path) as reader:
        with pytest.raises(BundleUnsupportedError, match="Unknown record kind"):
            list(reader.iter_records())


def test_iter_records_and_verify_refuse_a_known_kind_with_the_wrong_version(
    tmp_path: Path, registry: dict[str, RecordSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 1},))
    monkeypatch.setitem(REGISTRY, KIND, RecordSpec(kind=KIND, version=2, parse=lambda payload: payload))
    with BundleReader(path) as reader:
        with pytest.raises(BundleUnsupportedError, match="Unsupported version"):
            list(reader.iter_records())
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem is not None
    assert "Unsupported version" in verdict.first_problem


def test_iter_records_requires_an_integer_version(tmp_path: Path, registry: dict[str, RecordSpec]) -> None:
    path = _raw_bundle(tmp_path, records=({"kind": KIND},))
    with BundleReader(path) as reader:
        with pytest.raises(BundleFormatError, match="integer version"):
            list(reader.iter_records())


def test_iter_records_calls_the_registered_parser(
    tmp_path: Path, registry: dict[str, RecordSpec], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, object]] = []

    def parse(payload: dict[str, object]) -> dict[str, object]:
        seen.append(payload)
        return payload

    monkeypatch.setitem(REGISTRY, KIND, RecordSpec(kind=KIND, version=1, parse=parse))
    path, _receipt = _write_bundle(tmp_path, records=({"seq": 1, "action": "A"},))
    with BundleReader(path) as reader:
        list(reader.iter_records())
    assert seen == [{"seq": 1, "action": "A"}]


def test_legacy_invalid_utf8_is_a_bundle_format_error(tmp_path: Path) -> None:
    header = {
        "spec": "trace-audit-v1",
        "canonicalization": "trace-canonical-json-v1",
        "last_seq": 1,
    }
    path = tmp_path / "bad.jsonl"
    path.write_bytes((json.dumps(header) + "\n").encode("utf-8") + b"\xff\xfe\n")
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem == "Legacy export is not valid UTF-8"


def test_legacy_header_last_seq_is_verified(tmp_path: Path) -> None:
    header = {
        "spec": "trace-audit-v1",
        "canonicalization": "trace-canonical-json-v1",
        "last_seq": 5,
    }
    path = tmp_path / "audit.jsonl"
    path.write_text(json.dumps(header) + "\n" + json.dumps({"seq": 1}) + "\n", encoding="utf-8")
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem == "Legacy header last_seq does not match the records"


def test_legacy_header_count_is_verified(tmp_path: Path) -> None:
    path = tmp_path / "devices.jsonl"
    path.write_text(
        json.dumps({"spec": "devices/1", "records": 2}) + "\n" + json.dumps({"serial": "S1"}) + "\n",
        encoding="utf-8",
    )
    with BundleReader(path) as reader:
        verdict = reader.verify()
    assert not verdict.ok
    assert verdict.first_problem == "Legacy header record count does not match the records"


def test_legacy_envelope_detection_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = b'{"alg": "x", "iterations": 1000, "salt": "s", "nonce": "n", "ciphertext": "' + b"A" * (70 * 1024) + b'"}'
    path = tmp_path / "envelope.sealed"
    path.write_bytes(body)

    def refuse(*args: object, **kwargs: object) -> str:
        raise AssertionError("the whole file must not be read")

    monkeypatch.setattr(Path, "read_text", refuse)
    envelope = legacy_envelope(path)
    assert envelope is not None
    assert envelope.get("iterations") == 1000


def test_streaming_renderers_match_the_buffered_forms() -> None:
    records: list[dict[str, Any]] = [{"a": 1, "s": "x"}, {"b": [1, 2], "s": "y"}]
    assert "".join(formats.iter_jsonl(records)) == formats.render_jsonl(records)
    assert "".join(formats.iter_json(records)) == formats.render_json(records)
    assert formats.render_json(records) == json.dumps(records, ensure_ascii=False, indent=2)
    rows = [["a", 1], ["b", 2]]
    columns = ["k", "v"]
    assert "".join(formats.iter_csv(rows, columns)) == formats.render_csv(rows, columns)


def test_jsonl_renderer_is_lazy() -> None:
    def _records() -> Iterator[dict[str, object]]:
        yield {"seq": 1}
        raise AssertionError("iter_jsonl consumed past the first record")

    stream = formats.iter_jsonl(_records())
    assert next(stream) == '{"seq": 1}\n'


def test_gzip_record_stream_decompresses_with_a_memory_bound() -> None:
    import gzip
    import io
    import tracemalloc

    from trace_core.bundles.errors import BundleFormatError
    from trace_core.bundles.reader import BundleReader

    reader = object.__new__(BundleReader)
    reader._manifest = {"records": [{"kind": "system", "version": 1, "count": 1}], "attachments": []}
    reader._header = {"compression": "gzip"}
    handle = io.BytesIO(gzip.compress(b"\x00" * (16 * 1024 * 1024)))
    tracemalloc.start()
    try:
        with pytest.raises(BundleFormatError):
            list(reader._iter_record_frames(handle))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 6 * 1024 * 1024, f"decompression peak {peak} bytes is not bounded"


def test_gzip_frames_cross_multiple_buffers_and_preserve_footer() -> None:
    import gzip
    import io

    reader = object.__new__(BundleReader)
    reader._manifest = {"records": [{"kind": "system", "version": 1, "count": 10001}], "attachments": []}
    reader._header = {"compression": "gzip"}
    small = struct.pack("<Q", 248) + bytes(248)
    large = struct.pack("<Q", 1500000) + bytes(1500000)
    payload = small * 5000 + large + small * 5000
    handle = io.BytesIO(gzip.compress(payload) + b"footer")
    assert b"".join(reader._iter_record_frames(handle)) == payload
    assert handle.read() == b"footer"
