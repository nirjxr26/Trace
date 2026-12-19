"""Bundle export, decryption, verification and listing service."""

import importlib
import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from trace_core import __version__
from trace_core.audit.repository import SqlAlchemyAuditRepository
from trace_core.bundles import formats
from trace_core.bundles.errors import BundleError, BundleFormatError, BundleUnsupportedError
from trace_core.bundles.profiles import PROFILES, Profile
from trace_core.bundles.reader import BundleReader, classify_file, legacy_envelope
from trace_core.bundles.receipt import AttachmentReceipt, BundleReceipt, BundleVerdict
from trace_core.bundles.records import SYSTEM_KIND, ensure_system_record
from trace_core.bundles.registry import get_record, producer_for
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import ATTACHMENT_MAX_BYTES, CONTAINER_VERSION, SEAL_AAD, SPEC
from trace_core.bundles.writer import BundleWriter
from trace_core.core import sealed_stream
from trace_core.core.canonical import canonical_ts
from trace_core.core.clock import now_utc
from trace_core.core.database import session as session_mod
from trace_core.core.database.session import DatabaseSessionManager, sanitized_db_identity
from trace_core.core.errors import ValidationError
from trace_core.core.fs import (
    atomic_write_bytes,
    atomic_write_lines,
    check_contained,
    ensure_dir,
    fsync_dir,
    sha256_file,
)
from trace_core.core.operators import current_identity, find_operator
from trace_core.core.settings import settings

ATTACHMENTS_KEY = "__attachments__"

_QUERY_FIELDS = ("case_number", "action", "actor", "device_serial", "since", "until", "from_seq", "to_seq")
_PROFILE_FILTERS: dict[str, frozenset[str]] = {
    "audit-full": frozenset(),
    "audit-extract": frozenset(_QUERY_FIELDS),
    "case-dossier": frozenset({"case_number", "since", "until"}),
    "device-export": frozenset({"case_number", "device_serial", "since", "until"}),
    "imaging-export": frozenset({"case_number", "since", "until"}),
}
_PRODUCER_MODULES = (
    "trace_core.audit.export",
    "trace_core.devices.export",
    "trace_core.imaging.export",
    "trace_core.cases.export",
)
_RENDERED_FORMATS = frozenset({"jsonl", "json", "csv", "html"})
_SUFFIXES = {
    "bundle": "trcb",
    "legacy": "jsonl",
    "jsonl": "jsonl",
    "json": "json",
    "csv": "csv",
    "html": "html",
}


@dataclass(frozen=True)
class ExportRequest:
    profile: str = "audit-full"
    query: BundleQuery | None = None
    format: str = "bundle"
    encrypt: bool = False
    gzip: bool = False
    include_artifacts: bool = False
    out: str | Path | None = None
    passphrase: str | None = None


def export_bundle(manager: DatabaseSessionManager | None, request: ExportRequest) -> BundleReceipt:
    manager = manager or session_mod.db_manager
    started = time.monotonic()
    profile = _profile(request.profile)
    query = request.query.normalize() if request.query is not None else None
    _validate_query(profile, query)
    fmt = request.format.lower()
    if fmt != "bundle" and (request.encrypt or request.gzip or request.include_artifacts):
        raise BundleUnsupportedError("Encryption, compression and attachments require bundle format")
    if fmt == "legacy":
        if profile.name != "audit-full":
            raise BundleUnsupportedError("Legacy JSONL export is only available for audit-full")
        return _export_legacy(manager, request, started)
    if fmt == "bundle":
        return _export_container(manager, request, profile, query, started)
    if fmt in _RENDERED_FORMATS:
        return _export_rendered(manager, request, profile, query, fmt, started)
    raise BundleUnsupportedError(f"Unsupported export format: {request.format}")


def decrypt_bundle(
    path: str | Path,
    out: str | Path | None = None,
    passphrase: str | None = None,
    force: bool = False,
) -> BundleReceipt:
    started = time.monotonic()
    source = Path(path)
    if not source.is_file():
        raise BundleFormatError(f"Bundle file not found: {source}")
    destination = Path(out) if out is not None else _plain_destination(source)
    if destination.exists() and not force:
        raise ValidationError(f"Refusing to overwrite existing file: {destination} (use force)")
    if destination.resolve() == source.resolve():
        raise ValidationError("Refusing to decrypt a bundle onto itself")
    ensure_dir(destination.parent)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / destination.name
        receipt = _decrypt_to(source, staged, passphrase, started)
        if force:
            os.replace(staged, destination)
        else:
            try:
                os.link(staged, destination)
            except FileExistsError as exc:
                raise ValidationError("The output file already exists.") from exc
        fsync_dir(destination.parent)
        return replace(receipt, path=destination)


def _decrypt_to(source: Path, destination: Path, passphrase: str | None, started: float) -> BundleReceipt:
    kdf_iterations: int | None = None
    sealed = False
    if _has_magic(source, sealed_stream.MAGIC):
        if not passphrase:
            raise ValidationError("A non-empty passphrase is required to open this bundle.")
        info = sealed_stream.open_file(source, destination, passphrase, aad=SEAL_AAD)
        kdf_iterations = info.iterations
        sealed = True
    else:
        envelope = legacy_envelope(source)
        if envelope is not None:
            if not passphrase:
                raise ValidationError("A non-empty passphrase is required to open this bundle.")
            from trace_core.audit.vault import decrypt_bytes

            plain = decrypt_bytes(source.read_bytes(), passphrase)
            atomic_write_bytes(destination, plain)
            iterations = envelope.get("iterations")
            if isinstance(iterations, int) and not isinstance(iterations, bool):
                kdf_iterations = iterations
            sealed = True
        else:
            with source.open("rb") as reader, destination.open("xb") as writer:
                os.chmod(destination, 0o600)
                shutil.copyfileobj(reader, writer, 1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
    return _receipt_for_plain(
        destination, sealed=sealed, kdf_iterations=kdf_iterations, elapsed_seconds=time.monotonic() - started
    )


def verify_bundle(
    path: str | Path,
    passphrase: str | None = None,
    anchor: str | Path | None = None,
) -> BundleVerdict:
    _load_producers()
    try:
        with BundleReader(path, passphrase) as reader:
            verdict = reader.verify()
            if anchor is not None and verdict.ok:
                verdict = _apply_anchor(anchor, verdict, reader)
        return verdict
    except BundleError as exc:
        return BundleVerdict(
            ok=False,
            profile=None,
            subset=False,
            records_checked=0,
            first_problem=str(exc),
            key_problem=None,
            unknown_kinds=(),
            attachments_checked=0,
        )


def list_bundles(root: str | Path | None = None) -> list[dict[str, Any]]:
    base = Path(root) if root is not None else Path(settings.storage_root) / "exports"
    if not base.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(base.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            check_contained(path, base, what="export listing")
        except ValueError:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        sealed, envelope = classify_file(path)
        entries.append(
            {
                "name": path.relative_to(base).as_posix(),
                "size": info.st_size,
                "sealed": sealed or envelope is not None,
                "modified": canonical_ts(datetime.fromtimestamp(info.st_mtime, UTC)),
            }
        )
    return entries


def _profile(name: str) -> Profile:
    profile = PROFILES.get(name)
    if profile is None:
        raise BundleUnsupportedError(f"Unknown bundle profile: {name}")
    return profile


def _validate_query(profile: Profile, query: BundleQuery | None) -> None:
    data = query.to_dict() if query is not None else {}
    supported = _PROFILE_FILTERS.get(profile.name, frozenset())
    unsupported = sorted(set(data) - supported)
    if unsupported:
        raise BundleUnsupportedError(f"Profile {profile.name} does not support filters: {', '.join(unsupported)}")
    if profile.subset and not data:
        raise ValidationError(f"Profile {profile.name} is a subset extract; at least one filter is required.")


def _load_producers() -> None:
    for name in _PRODUCER_MODULES:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise


def _destination(request: ExportRequest, fmt: str, *, sealed: bool) -> Path:
    if request.out is not None:
        return Path(request.out)
    stamp = now_utc().strftime("%Y-%m-%d-%H%M%S-%f")
    name = f"{request.profile}-{stamp}.{_SUFFIXES[fmt]}"
    if sealed:
        name += ".sealed"
    return ensure_dir(Path(settings.storage_root) / "exports") / name


def _system_record(session: Session, manager: DatabaseSessionManager) -> dict[str, Any]:
    name, host = current_identity()
    operator = find_operator(session, name, host)
    tip_seq, tip_chain = SqlAlchemyAuditRepository(session).head()
    return {
        "app_version": __version__,
        "tool_version": __version__,
        "protocol": f"{SPEC}/{CONTAINER_VERSION}",
        "database": sanitized_db_identity(manager.url),
        "operator": {
            "name": name,
            "host": host,
            "role": operator.role if operator is not None else "unprovisioned",
        },
        "captured_at": canonical_ts(now_utc()),
        "ledger_tip": {"last_seq": tip_seq, "last_chain": tip_chain},
    }


def _iter_records(
    session: Session,
    manager: DatabaseSessionManager,
    profile: Profile,
    query: BundleQuery,
    system: dict[str, Any] | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    ensure_system_record()
    yield SYSTEM_KIND, system if system is not None else _system_record(session, manager)
    for kind in profile.record_kinds:
        if kind == SYSTEM_KIND:
            continue
        producer = producer_for(kind)
        if producer is None:
            raise BundleUnsupportedError(f"No producer registered for record kind: {kind}")
        for payload in producer(session, query):
            yield kind, payload


def _split_attachments(payload: dict[str, Any]) -> tuple[dict[str, Any], tuple[tuple[str, str, Path], ...]]:
    data = dict(payload)
    raw = data.pop(ATTACHMENTS_KEY, None)
    if raw is None:
        return data, ()
    if not isinstance(raw, (list, tuple)):
        raise BundleFormatError(f"{ATTACHMENTS_KEY} must be a list")
    entries: list[tuple[str, str, Path]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise BundleFormatError("Attachment entry is not an object")
        try:
            entries.append((str(item["name"]), str(item["media_type"]), Path(item["path"])))
        except KeyError as exc:
            raise BundleFormatError("Attachment entry requires name, media_type and path") from exc
    return data, tuple(entries)


def _export_container(
    manager: DatabaseSessionManager,
    request: ExportRequest,
    profile: Profile,
    query: BundleQuery | None,
    started: float,
) -> BundleReceipt:
    if request.encrypt and not request.passphrase:
        raise ValidationError("A non-empty passphrase is required for encrypted export.")
    passphrase = request.passphrase if request.encrypt else None
    target = _destination(request, "bundle", sealed=passphrase is not None)
    _load_producers()
    selected = query if query is not None else BundleQuery()
    with manager.session() as session:
        tip_seq, tip_chain = SqlAlchemyAuditRepository(session).head()
        writer = BundleWriter(
            target,
            profile.name,
            query,
            gzip=request.gzip,
            passphrase=passphrase,
            ledger_tip=(tip_seq, tip_chain),
            captured_at=canonical_ts(now_utc()),
        )
        attachments: list[tuple[str, str, Path]] = []
        omitted: list[str] = []
        with writer:
            for kind, payload in _iter_records(session, manager, profile, selected):
                data, produced = _split_attachments(payload)
                if kind == "imaging_manifest" and data.get("reason") and not data.get("manifest_attachment"):
                    omitted.append(f"{data['operation_id']}-manifest.json: {data['reason']}")
                if kind == "imaging_manifest" and data.get("image_reason"):
                    omitted.append(f"{data['operation_id']}-image.bin: {data['image_reason']}")
                for name, media_type, path in produced:
                    if not request.include_artifacts:
                        omitted.append(name)
                    elif path.stat().st_size > ATTACHMENT_MAX_BYTES:
                        omitted.append(f"{name}: exceeds attachment cap")
                    else:
                        attachments.append((name, media_type, path))
                writer.add(kind, data)
            for name, media_type, source in attachments:
                writer.add_attachment(name, media_type, source)
            if omitted:
                writer.mark_subset()
        receipt = writer.close()
    return replace(receipt, omitted_artifacts=tuple(omitted))


class _SeqBounds:
    __slots__ = ("first", "last")

    def __init__(self) -> None:
        self.first: int | None = None
        self.last: int | None = None

    def add(self, value: Any) -> None:
        if isinstance(value, int) and not isinstance(value, bool):
            self.first = value if self.first is None else min(self.first, value)
            self.last = value if self.last is None else max(self.last, value)


def _record_version(kind: str) -> int:
    spec = get_record(kind)
    return spec.version if spec is not None else 1


def _rendered_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    data, _attachments = _split_attachments(payload)
    return {"kind": kind, "v": _record_version(kind), **data}


def _rendered_rows(
    session: Session,
    manager: DatabaseSessionManager,
    profile: Profile,
    query: BundleQuery,
    system: dict[str, Any],
    counts: dict[str, int],
    bounds: _SeqBounds,
) -> Iterator[dict[str, Any]]:
    for kind, payload in _iter_records(session, manager, profile, query, system=system):
        row = _rendered_payload(kind, payload)
        counts[kind] = counts.get(kind, 0) + 1
        bounds.add(row.get("seq"))
        yield row


def _export_rendered(
    manager: DatabaseSessionManager,
    request: ExportRequest,
    profile: Profile,
    query: BundleQuery | None,
    fmt: str,
    started: float,
) -> BundleReceipt:
    if request.include_artifacts:
        raise BundleUnsupportedError("Attachments are only supported in bundle format")
    target = _destination(request, fmt, sealed=False)
    _load_producers()
    selected = query if query is not None else BundleQuery()
    counts: dict[str, int] = {}
    bounds = _SeqBounds()
    tip_seq: int | None = None
    with manager.session() as session:
        system = _system_record(session, manager)
        ledger_tip = system.get("ledger_tip")
        if isinstance(ledger_tip, dict) and isinstance(ledger_tip.get("last_seq"), int):
            tip_seq = ledger_tip["last_seq"]
        rows = _rendered_rows(session, manager, profile, selected, system, counts, bounds)
        if fmt == "html":
            sections = (
                (f"{kind} (v{_record_version(kind)})", group)
                for kind, group in groupby(rows, key=lambda row: row["kind"])
            )
            atomic_write_lines(target, formats.iter_html(profile.name, sections))
        elif fmt == "csv":
            atomic_write_lines(target, formats.iter_table_csv(rows))
        else:
            if fmt == "jsonl":
                atomic_write_lines(target, formats.iter_jsonl(rows))
            else:
                atomic_write_lines(target, formats.iter_json(rows))
    return BundleReceipt(
        path=target,
        profile=profile.name,
        format=fmt,
        filters=query.to_dict() if query is not None else None,
        records=counts,
        attachments=(),
        first_seq=bounds.first,
        last_seq=bounds.last,
        tip_seq=tip_seq,
        sha256=sha256_file(target),
        key_id="",
        sealed=False,
        kdf_iterations=None,
        elapsed_seconds=time.monotonic() - started,
    )


def _export_legacy(
    manager: DatabaseSessionManager,
    request: ExportRequest,
    started: float,
) -> BundleReceipt:
    target = _destination(request, "legacy", sealed=False)
    with manager.session() as session:
        from trace_core.audit.exporter import export_bundle as export_legacy

        written = Path(export_legacy(session, target))
        tip_seq, _tip_chain = SqlAlchemyAuditRepository(session).head()
    rows = _legacy_rows(written)
    last_seq = tip_seq if rows else None
    return BundleReceipt(
        path=written,
        profile="audit-full",
        format="legacy",
        filters=None,
        records={"audit_event": rows},
        attachments=(),
        first_seq=1 if rows else None,
        last_seq=last_seq,
        tip_seq=last_seq,
        sha256=sha256_file(written),
        key_id="",
        sealed=False,
        kdf_iterations=None,
        elapsed_seconds=time.monotonic() - started,
    )


def _legacy_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        return max(sum(1 for line in handle if line.strip()) - 1, 0)


def _plain_destination(path: Path) -> Path:
    if path.name.endswith(".sealed"):
        return path.with_name(path.name[: -len(".sealed")])
    return path.with_name(path.name + ".jsonl")


def _has_magic(path: Path, magic: bytes) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(magic)) == magic
    except OSError:
        return False


def _receipt_for_plain(
    path: Path,
    *,
    sealed: bool,
    kdf_iterations: int | None,
    elapsed_seconds: float,
) -> BundleReceipt:
    profile = "legacy"
    fmt = "legacy"
    filters: dict[str, Any] | None = None
    records: dict[str, int] = {}
    attachments: list[AttachmentReceipt] = []
    first_seq: int | None = None
    last_seq: int | None = None
    tip_seq: int | None = None
    key_id = ""
    with BundleReader(path) as reader:
        manifest = reader.manifest
        header = reader.header
        footer = reader.footer
        if manifest is not None:
            profile = str(manifest.get("profile", ""))
            fmt = str(header.get("spec", SPEC))
            raw_filters = header.get("filters")
            filters = raw_filters if isinstance(raw_filters, dict) else None
            for entry in manifest.get("records", []):
                if isinstance(entry, dict):
                    kind = entry.get("kind")
                    count = entry.get("count")
                    if isinstance(kind, str) and isinstance(count, int):
                        records[kind] = count
            media = {
                str(entry.get("name")): str(entry.get("media_type", "application/octet-stream"))
                for entry in manifest.get("attachments", [])
                if isinstance(entry, dict)
            }
            for entry in (footer or {}).get("attachments", []):
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name"))
                size = entry.get("size")
                digest = entry.get("sha256")
                attachments.append(
                    AttachmentReceipt(
                        name=name,
                        media_type=media.get(name, "application/octet-stream"),
                        size=size if isinstance(size, int) else 0,
                        sha256=digest if isinstance(digest, str) else "",
                    )
                )
            if footer is not None:
                first_seq = footer.get("first_seq")
                last_seq = footer.get("last_seq")
            key_id = str(header.get("key_id", ""))
            ledger_tip = header.get("ledger_tip")
            if isinstance(ledger_tip, dict) and isinstance(ledger_tip.get("last_seq"), int):
                tip_seq = ledger_tip["last_seq"]
        else:
            for record in reader.iter_records():
                kind = str(record.get("kind", ""))
                records[kind] = records.get(kind, 0) + 1
                seq = record.get("seq")
                if isinstance(seq, int) and not isinstance(seq, bool):
                    first_seq = seq if first_seq is None else min(first_seq, seq)
                    last_seq = seq if last_seq is None else max(last_seq, seq)
            ledger_tip = header.get("ledger_tip")
            if isinstance(ledger_tip, dict) and isinstance(ledger_tip.get("last_seq"), int):
                tip_seq = ledger_tip["last_seq"]
    return BundleReceipt(
        path=path,
        profile=profile,
        format=fmt,
        filters=filters,
        records=records,
        attachments=tuple(attachments),
        first_seq=first_seq,
        last_seq=last_seq,
        tip_seq=tip_seq,
        sha256=sha256_file(path),
        key_id=key_id,
        sealed=sealed,
        kdf_iterations=kdf_iterations,
        elapsed_seconds=elapsed_seconds,
    )


@dataclass(frozen=True)
class _AnchorResult:
    is_valid: bool
    last_seq: int | None


def _apply_anchor(anchor: str | Path, verdict: BundleVerdict, reader: BundleReader) -> BundleVerdict:
    from trace_core.audit.anchor import check_anchor_match, read_anchor
    from trace_core.core.errors import AuditTamperError

    try:
        data = read_anchor(anchor)
    except (OSError, ValueError) as exc:
        return replace(verdict, ok=False, first_problem=f"Unreadable anchor file: {anchor} ({exc})")
    if not isinstance(data, dict):
        return replace(verdict, ok=False, first_problem=f"Anchor file {anchor} is not an anchor")
    footer = reader.footer or {}
    tip_seq: object = footer.get("last_seq")
    if not verdict.subset:
        tip = reader.header.get("ledger_tip")
        if isinstance(tip, dict) and tip.get("last_seq") is not None:
            tip_seq = tip.get("last_seq")
    result = _AnchorResult(
        is_valid=True,
        last_seq=tip_seq if isinstance(tip_seq, int) and not isinstance(tip_seq, bool) else None,
    )
    anchor_seq = data.get("last_seq")
    chains = reader.chain_map()
    anchored_chain = None
    if isinstance(anchor_seq, int) and not isinstance(anchor_seq, bool):
        anchored_chain = chains.get(anchor_seq)
    try:
        check_anchor_match(result, data, anchored_chain)
    except AuditTamperError as exc:
        return replace(verdict, ok=False, first_problem=str(exc))
    if not isinstance(anchor_seq, int) or isinstance(anchor_seq, bool):
        return replace(verdict, ok=False, first_problem="Anchor is missing an integer last_seq")
    if anchored_chain is None:
        return replace(
            verdict,
            ok=False,
            first_problem=f"Anchor is for record {anchor_seq}, but this bundle does not contain it",
        )
    return verdict
