"""Bundle writer: streaming container assembly with atomic replace."""

import hashlib
import json
import os
import struct
import tempfile
import time
from collections.abc import Mapping
from gzip import GzipFile
from pathlib import Path
from types import TracebackType
from typing import IO, Any, BinaryIO, Self

from trace_core import __version__
from trace_core.audit.signing import sign_bytes
from trace_core.bundles.errors import BundleFormatError, BundleUnsupportedError
from trace_core.bundles.manifest import (
    BundleManifest,
    ManifestAttachment,
    ManifestRecord,
    manifest_sha256,
)
from trace_core.bundles.profiles import PROFILES, Profile
from trace_core.bundles.receipt import AttachmentReceipt, BundleReceipt
from trace_core.bundles.registry import get_record
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.spec import (
    ATTACHMENT_MAX_BYTES,
    COMPRESSION_GZIP,
    COMPRESSION_NONE,
    CONTAINER_VERSION,
    FOOTER_MAX_BYTES,
    HEADER_MAX_BYTES,
    MAGIC,
    MANIFEST_MAX_BYTES,
    RECORD_MAX_BYTES,
    RECORD_RESERVED_FIELDS,
    SEAL_AAD,
    SPEC,
)
from trace_core.core import sealed_stream
from trace_core.core.canonical import canonical_json, canonical_ts
from trace_core.core.clock import now_utc
from trace_core.core.fs import _atomic_write, fsync_dir, sha256_file

_CHUNK_SIZE = 1024 * 1024


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise BundleFormatError(f"Record is not serializable JSON: {exc}") from exc
    return text.encode("utf-8")


def _frame(raw: bytes, cap: int, what: str) -> bytes:
    if len(raw) > cap:
        raise BundleFormatError(f"{what} section is {len(raw)} bytes, over the {cap} byte cap")
    return struct.pack("<Q", len(raw)) + raw


def _signable(section: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in section.items() if key not in ("key_id", "signature")}


class BundleWriter:
    def __init__(
        self,
        path: str | Path,
        profile: str,
        query: BundleQuery | None = None,
        *,
        gzip: bool = False,
        passphrase: str | None = None,
        ledger_tip: tuple[int, str | None] | None = None,
        captured_at: str | None = None,
    ) -> None:
        self._path = Path(path)
        profile_spec = PROFILES.get(profile)
        if profile_spec is None:
            raise BundleUnsupportedError(f"Unknown bundle profile: {profile}")
        self._profile: Profile = profile_spec
        self._profile_name = profile
        self._query = query.normalize() if query is not None else None
        self._gzip = gzip
        self._passphrase = passphrase
        self._ledger_tip = ledger_tip
        self._captured_at = captured_at
        self._body_path: Path | None = None
        self._body: BinaryIO | None = None
        self._record_stream: GzipFile | None = None
        self._record_hasher = hashlib.sha256()
        self._counts: dict[str, int] = {}
        self._versions: dict[str, int] = {}
        self._attachments: list[ManifestAttachment] = []
        self._attachment_receipts: list[AttachmentReceipt] = []
        self._attachment_names: set[str] = set()
        self._first_seq: int | None = None
        self._last_seq: int | None = None
        self._last_chain: str | None = None
        self._attachments_started = False
        self._entered = False
        self._closed = False
        self._receipt: BundleReceipt | None = None
        self._started = 0.0
        self._subset_override = False

    def __enter__(self) -> Self:
        if self._entered:
            raise BundleFormatError("Bundle writer already entered")
        if not self._path.parent.is_dir():
            raise BundleFormatError(f"Output directory does not exist: {self._path.parent}")
        fd, name = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".body")
        self._body_path = Path(name)
        self._body = os.fdopen(fd, "w+b")
        if self._gzip:
            self._record_stream = GzipFile(filename="", mode="wb", fileobj=self._body, mtime=0)
        self._entered = True
        self._started = time.monotonic()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            self._abort()
            return
        self.close()

    def add(self, kind: str, payload: Mapping[str, Any]) -> None:
        body = self._require_open()
        if self._attachments_started:
            raise BundleFormatError("Records cannot follow attachments")
        spec = get_record(kind)
        if spec is None:
            raise BundleUnsupportedError(f"Unregistered record kind: {kind}")
        if kind not in self._profile.record_kinds:
            raise BundleUnsupportedError(f"Record kind {kind} is not part of profile {self._profile.name}")
        reserved = tuple(key for key in RECORD_RESERVED_FIELDS if key in payload)
        if reserved:
            raise BundleFormatError(f"Record payload uses reserved fields: {reserved}")
        record = {"kind": kind, "v": spec.version, **payload}
        frame = _frame(_json_bytes(record), RECORD_MAX_BYTES, f"record {kind}")
        self._record_hasher.update(frame)
        if self._record_stream is not None:
            self._record_stream.write(frame)
        else:
            body.write(frame)
        self._counts[kind] = self._counts.get(kind, 0) + 1
        self._versions[kind] = spec.version
        self._track_seq(payload)

    def add_attachment(self, name: str, media_type: str, source: Path) -> None:
        import re

        from trace_core.core.fs import check_contained
        from trace_core.core.settings import settings

        body = self._require_open()
        if name in self._attachment_names:
            raise BundleFormatError(f"Duplicate attachment name: {name}")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
            raise BundleFormatError(f"Attachment name is not one safe path component: {name!r}")
        source_path = check_contained(Path(source), settings.storage_root, what="attachment")
        if not source_path.is_file():
            raise BundleFormatError(f"Attachment is not a regular file: {source_path}")
        if source_path.stat().st_size > ATTACHMENT_MAX_BYTES:
            raise BundleFormatError(f"Attachment {name} exceeds the {ATTACHMENT_MAX_BYTES} byte cap")
        self._finish_record_stream()
        self._attachments_started = True
        hasher = hashlib.sha256()
        size = 0
        offset = body.tell()
        body.write(struct.pack("<Q", 0))
        try:
            with source_path.open("rb") as handle:
                while chunk := handle.read(_CHUNK_SIZE):
                    size += len(chunk)
                    if size > ATTACHMENT_MAX_BYTES:
                        raise BundleFormatError(f"Attachment {name} exceeds the {ATTACHMENT_MAX_BYTES} byte cap")
                    hasher.update(chunk)
                    body.write(chunk)
        except BaseException:
            body.seek(offset)
            body.truncate()
            raise
        end = body.tell()
        body.seek(offset)
        body.write(struct.pack("<Q", size))
        body.seek(end)
        self._attachments.append(ManifestAttachment(name=name, media_type=media_type))
        self._attachment_receipts.append(
            AttachmentReceipt(name=name, media_type=media_type, size=size, sha256=hasher.hexdigest())
        )
        self._attachment_names.add(name)

    def close(self) -> BundleReceipt:
        if self._closed:
            if self._receipt is None:
                raise BundleFormatError("Bundle writer was aborted")
            return self._receipt
        body = self._require_open()
        try:
            self._finish_record_stream()
            body.flush()
            created_at = canonical_ts(now_utc())
            manifest = self._build_manifest(created_at)
            header = self._build_header(manifest, created_at)
            footer = self._build_footer()
            header_frame = _frame(_json_bytes(header), HEADER_MAX_BYTES, "header")
            manifest_frame = _frame(_json_bytes(manifest.to_dict()), MANIFEST_MAX_BYTES, "manifest")
            footer_frame = _frame(_json_bytes(footer), FOOTER_MAX_BYTES, "footer")

            def _write(handle: IO[Any]) -> None:
                handle.write(MAGIC + bytes((CONTAINER_VERSION,)))
                for part in (header_frame, manifest_frame):
                    handle.write(part)
                body.seek(0)
                while chunk := body.read(_CHUNK_SIZE):
                    handle.write(chunk)
                handle.write(footer_frame)

            fd, pending_name = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".pending")
            os.close(fd)
            pending = Path(pending_name)
            sealed_info: sealed_stream.SealedInfo | None = None
            try:
                _atomic_write(pending, 0o600, _write, "utf-8", None, binary=True)
                if self._passphrase is not None:
                    sealed_info = sealed_stream.seal_file(pending, self._path, self._passphrase, aad=SEAL_AAD)
                else:
                    os.replace(pending, self._path)
                    fsync_dir(self._path.parent)
            finally:
                pending.unlink(missing_ok=True)
        except BaseException:
            self._abort()
            raise
        self._closed = True
        self._receipt = BundleReceipt(
            path=self._path,
            profile=self._profile_name,
            format=SPEC,
            filters=header["filters"],
            records=dict(self._counts),
            attachments=tuple(self._attachment_receipts),
            first_seq=self._first_seq,
            last_seq=self._last_seq,
            tip_seq=self._ledger_tip[0] if self._ledger_tip is not None else self._last_seq,
            sha256=sha256_file(self._path),
            key_id=str(header["key_id"]),
            sealed=sealed_info is not None,
            kdf_iterations=sealed_info.iterations if sealed_info is not None else None,
            elapsed_seconds=time.monotonic() - self._started,
        )
        self._cleanup_body()
        return self._receipt

    def _require_open(self) -> BinaryIO:
        if not self._entered or self._closed or self._body is None:
            raise BundleFormatError("Bundle writer is not open")
        return self._body

    def _track_seq(self, payload: Mapping[str, Any]) -> None:
        seq = payload.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            self._first_seq = seq if self._first_seq is None else min(self._first_seq, seq)
            if self._last_seq is not None and seq <= self._last_seq:
                raise BundleFormatError(f"Records must be in ascending sequence order: {seq} after {self._last_seq}")
            self._last_seq = seq
            chain = payload.get("chain_hash") or payload.get("chain")
            if isinstance(chain, str):
                self._last_chain = chain

    def _finish_record_stream(self) -> None:
        if self._record_stream is not None:
            self._record_stream.close()
            self._record_stream = None

    def _build_manifest(self, created_at: str) -> BundleManifest:
        return BundleManifest(
            profile=self._profile_name,
            profile_version=self._profile.version,
            records=tuple(
                ManifestRecord(kind=kind, version=self._versions[kind], count=count)
                for kind, count in self._counts.items()
            ),
            attachments=tuple(self._attachments),
            subset=self._subset(),
            filters=self._query.to_dict() if self._query is not None else None,
            app_version=__version__,
            created_at=created_at,
        )

    def mark_subset(self) -> None:
        self._subset_override = True

    def _subset(self) -> bool:
        if self._profile.subset or self._subset_override:
            return True
        return bool(self._query is not None and any(value is not None for value in self._query.to_dict().values()))

    def _build_header(self, manifest: BundleManifest, created_at: str) -> dict[str, Any]:
        tip_seq, tip_chain = self._ledger_tip if self._ledger_tip is not None else (self._last_seq, self._last_chain)
        ledger_tip: dict[str, Any] | None = None
        if tip_seq is not None:
            ledger_tip = {"last_seq": tip_seq, "last_chain": tip_chain}
        header: dict[str, Any] = {
            "spec": SPEC,
            "container_version": CONTAINER_VERSION,
            "profile": self._profile_name,
            "profile_version": self._profile.version,
            "created_at": created_at,
            "tool_version": __version__,
            "captured_at": self._captured_at or created_at,
            "ledger_tip": ledger_tip,
            "filters": self._query.to_dict() if self._query is not None else None,
            "subset": self._subset(),
            "compression": COMPRESSION_GZIP if self._gzip else COMPRESSION_NONE,
            "manifest_sha256": manifest_sha256(manifest),
        }
        key_id, signature = sign_bytes(canonical_json(header))
        header["key_id"] = key_id
        header["signature"] = signature
        return header

    def _build_footer(self) -> dict[str, Any]:
        footer: dict[str, Any] = {
            "records": dict(self._counts),
            "attachments": [
                {"name": attachment.name, "size": attachment.size, "sha256": attachment.sha256}
                for attachment in self._attachment_receipts
            ],
            "records_sha256": self._record_hasher.hexdigest(),
            "first_seq": self._first_seq,
            "last_seq": self._last_seq,
            "last_chain": self._last_chain,
        }
        key_id, signature = sign_bytes(canonical_json(footer))
        footer["key_id"] = key_id
        footer["signature"] = signature
        return footer

    def _cleanup_body(self) -> None:
        body = self._body
        self._body = None
        if body is not None:
            body.close()
        if self._body_path is not None:
            self._body_path.unlink(missing_ok=True)
            self._body_path = None

    def _abort(self) -> None:
        stream = self._record_stream
        self._record_stream = None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        self._cleanup_body()
        self._closed = True
