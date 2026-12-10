"""Bundle reader: container validation, streaming access, and legacy detection."""

import hashlib
import json
import os
import struct
import tempfile
import zlib
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Self

from trace_core.audit.signing import verify_bytes
from trace_core.bundles import legacy
from trace_core.bundles.errors import BundleError, BundleFormatError, BundleIntegrityError, BundleUnsupportedError
from trace_core.bundles.manifest import BundleManifest, manifest_sha256
from trace_core.bundles.receipt import BundleVerdict
from trace_core.bundles.registry import REGISTRY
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
    SEAL_AAD,
    SPEC,
)
from trace_core.core import sealed_stream
from trace_core.core.canonical import canonical_json

_CHUNK_SIZE = 1024 * 1024


def _read_exact(handle: BinaryIO, size: int, what: str) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise BundleFormatError(f"Truncated {what} section")
    return data


def _read_u64(handle: BinaryIO, what: str) -> int:
    return struct.unpack("<Q", _read_exact(handle, 8, what))[0]


def _read_raw_frame(handle: BinaryIO, cap: int, what: str) -> bytes:
    length = _read_u64(handle, what)
    if length > cap:
        raise BundleFormatError(f"{what} section is {length} bytes, over the {cap} byte cap")
    return _read_exact(handle, length, what)


def _decode_json(raw: bytes, what: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleFormatError(f"Invalid {what} JSON") from exc
    if not isinstance(data, dict):
        raise BundleFormatError(f"{what} section is not a JSON object")
    return data


def _read_json_frame(handle: BinaryIO, cap: int, what: str) -> dict[str, Any]:
    return _decode_json(_read_raw_frame(handle, cap, what), what)


def _signable(section: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in section.items() if key not in ("key_id", "signature")}


def _record_kind(record: Mapping[str, Any]) -> str:
    kind = record.get("kind")
    if not isinstance(kind, str) or not kind:
        raise BundleFormatError("Record is missing a string kind")
    return kind


def legacy_envelope(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return None
    if not head.lstrip().startswith(b"{"):
        return None
    if b'"ciphertext"' not in head or b'"alg"' not in head:
        return None
    try:
        data = json.loads(path.read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and {"alg", "salt", "nonce", "ciphertext"} <= set(data):
        return data
    return None


@dataclass(frozen=True)
class _ScanResult:
    header: dict[str, Any]
    manifest: dict[str, Any]
    footer: dict[str, Any]
    counts: dict[str, int]
    record_sha256: str
    seqs: tuple[int, ...]
    chain: str | None
    attachments: tuple[tuple[str, int, str], ...]
    trailing: bool
    records_checked: int
    attachments_checked: int


class BundleAttachment:
    def __init__(
        self,
        handle: BinaryIO,
        name: str,
        media_type: str,
        size: int,
        expected_size: int | None,
        expected_sha256: str | None,
    ) -> None:
        self.name = name
        self.media_type = media_type
        self.size = size
        self._handle = handle
        self._expected_size = expected_size
        self._expected_sha256 = expected_sha256
        self._remaining = size
        self._hasher = hashlib.sha256()
        self._verified = False

    def chunks(self) -> Iterator[bytes]:
        while self._remaining:
            data = self._handle.read(min(_CHUNK_SIZE, self._remaining))
            if not data:
                raise BundleFormatError(f"Truncated attachment {self.name}")
            self._remaining -= len(data)
            self._hasher.update(data)
            yield data
        self._verify()

    def finish(self) -> None:
        for _ in self.chunks():
            pass

    def _verify(self) -> None:
        if self._verified:
            return
        self._verified = True
        if self._expected_size is not None and self._expected_size != self.size:
            raise BundleIntegrityError(f"Attachment {self.name} size mismatch")
        digest = self._hasher.hexdigest()
        if self._expected_sha256 is not None and self._expected_sha256 != digest:
            raise BundleIntegrityError(f"Attachment {self.name} hash mismatch")


class BundleReader:
    def __init__(self, path: str | Path, passphrase: str | None = None) -> None:
        self._path = Path(path)
        self._passphrase = passphrase
        self._opened_path: Path | None = None
        self._kdf_iterations: int | None = None
        self._legacy = False
        self._header: dict[str, Any] | None = None
        self._manifest: dict[str, Any] | None = None
        self._footer: dict[str, Any] | None = None
        self._sections_end = 0
        self._file_size = 0
        self._entered = False

    def __enter__(self) -> Self:
        try:
            self._prepare_source()
            if not self._path.is_file():
                raise BundleFormatError(f"Bundle file not found: {self._path}")
            self._file_size = self._path.stat().st_size
            with self._path.open("rb") as handle:
                prefix = handle.read(len(MAGIC))
                if prefix != MAGIC:
                    self._legacy = True
                    self._header = legacy.read_header(self._path)
                    self._entered = True
                    return self
                version = handle.read(1)
                if not version:
                    raise BundleFormatError("Truncated container version")
                if version[0] != CONTAINER_VERSION:
                    raise BundleUnsupportedError(f"Unsupported bundle container version: {version[0]}")
                self._header = _read_json_frame(handle, HEADER_MAX_BYTES, "header")
                self._manifest = _read_json_frame(handle, MANIFEST_MAX_BYTES, "manifest")
                self._sections_end = handle.tell()
            header = self._header
            if header.get("spec") != SPEC:
                raise BundleFormatError(f"Unexpected bundle spec: {header.get('spec')!r}")
            if header.get("container_version") != CONTAINER_VERSION:
                raise BundleFormatError("Header container_version does not match the container")
            if header.get("compression") not in (COMPRESSION_NONE, COMPRESSION_GZIP):
                raise BundleUnsupportedError(f"Unsupported compression: {header.get('compression')!r}")
            self._entered = True
            return self
        except BaseException:
            self._cleanup_opened()
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._cleanup_opened()
        return None

    @property
    def sealed(self) -> bool:
        return self._opened_path is not None

    @property
    def kdf_iterations(self) -> int | None:
        return self._kdf_iterations

    def _prepare_source(self) -> None:
        if not self._path.is_file():
            return
        with self._path.open("rb") as handle:
            prefix = handle.read(len(sealed_stream.MAGIC))
        if prefix == sealed_stream.MAGIC:
            self._open_sealed()
            return
        envelope = legacy_envelope(self._path)
        if envelope is not None:
            self._open_legacy_envelope(envelope)

    def _open_sealed(self) -> None:
        if not self._passphrase:
            raise BundleError("Bundle is sealed; a passphrase is required.")
        target = self._opened_temp()
        info = sealed_stream.open_file(self._path, target, self._passphrase, aad=SEAL_AAD)
        self._kdf_iterations = info.iterations
        self._opened_path = target
        self._path = target

    def _open_legacy_envelope(self, envelope: dict[str, Any]) -> None:
        if not self._passphrase:
            raise BundleError("Bundle is sealed; a passphrase is required.")
        from trace_core.audit.vault import decrypt_bytes

        plain = decrypt_bytes(self._path.read_bytes(), self._passphrase)
        target = self._opened_temp()
        target.write_bytes(plain)
        iterations = envelope.get("iterations")
        if isinstance(iterations, int) and not isinstance(iterations, bool):
            self._kdf_iterations = iterations
        self._opened_path = target
        self._path = target

    def _opened_temp(self) -> Path:
        fd, name = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".opened")
        os.close(fd)
        target = Path(name)
        target.unlink()
        return target

    def _cleanup_opened(self) -> None:
        if self._opened_path is not None:
            self._opened_path.unlink(missing_ok=True)
            self._opened_path = None

    @property
    def header(self) -> dict[str, Any]:
        self._require_entered()
        if self._header is None:
            raise BundleFormatError("Bundle header is unavailable")
        return self._header

    @property
    def manifest(self) -> dict[str, Any] | None:
        self._require_entered()
        return self._manifest

    @property
    def footer(self) -> dict[str, Any] | None:
        self._require_entered()
        if self._legacy:
            return None
        if self._footer is None:
            self._footer = self._scan_footer()
        return self._footer

    def iter_records(self) -> Iterator[dict[str, Any]]:
        self._require_entered()
        if self._legacy:
            yield from legacy.iter_legacy(self._path)
            return
        with self._path.open("rb") as handle:
            handle.seek(self._sections_end)
            for frame in self._iter_record_frames(handle):
                record = _decode_json(frame[8:], "record")
                _record_kind(record)
                yield record

    def iter_attachments(self) -> Iterator[BundleAttachment]:
        self._require_entered()
        if self._legacy:
            return
        footer = self.footer or {}
        raw_footer_attachments = footer.get("attachments", [])
        expected = {str(entry.get("name")): entry for entry in raw_footer_attachments if isinstance(entry, dict)}
        entries = self._manifest_attachments()
        with self._path.open("rb") as handle:
            handle.seek(self._sections_end)
            for _frame in self._iter_record_frames(handle):
                pass
            for entry in entries:
                name = str(entry.get("name"))
                media_type = str(entry.get("media_type", "application/octet-stream"))
                length = _read_u64(handle, "attachment")
                if length > ATTACHMENT_MAX_BYTES:
                    raise BundleFormatError(
                        f"attachment section is {length} bytes, over the {ATTACHMENT_MAX_BYTES} byte cap"
                    )
                if handle.tell() + length > self._file_size:
                    raise BundleFormatError("Truncated attachment section")
                expected_entry = expected.get(name)
                expected_size = None
                expected_sha256 = None
                if expected_entry is not None:
                    size_value = expected_entry.get("size")
                    if isinstance(size_value, int) and not isinstance(size_value, bool):
                        expected_size = size_value
                    hash_value = expected_entry.get("sha256")
                    if isinstance(hash_value, str):
                        expected_sha256 = hash_value
                attachment = BundleAttachment(handle, name, media_type, length, expected_size, expected_sha256)
                yield attachment
                attachment.finish()

    def verify(self, allow_unknown: bool = False) -> BundleVerdict:
        self._require_entered()
        if self._legacy:
            return self._verify_legacy()
        problems: list[str] = []
        key_problem: str | None = None
        unknown: tuple[str, ...] = ()
        records_checked = 0
        attachments_checked = 0
        try:
            scan = self._scan_for_verify()
            records_checked = scan.records_checked
            attachments_checked = scan.attachments_checked
            unknown = tuple(sorted(kind for kind in scan.counts if kind not in REGISTRY))
            if scan.trailing:
                problems.append("Trailing bytes after footer")
            signature_problems, key_problem = self._check_signatures(scan)
            problems.extend(signature_problems)
            problems.extend(self._check_hashes(scan))
            problems.extend(self._check_counts(scan))
            problems.extend(self._check_sequences(scan))
            problems.extend(self._check_attachments(scan))
            if unknown and not allow_unknown:
                problems.append(f"Unknown record kind: {unknown[0]}")
        except BundleError as exc:
            problems.append(str(exc))
        except (OSError, ValueError, struct.error, UnicodeDecodeError, RecursionError) as exc:
            problems.append(f"Bundle unreadable: {exc}")
        except zlib.error as exc:
            problems.append(f"Bundle compression error: {exc}")
        return self._verdict(problems, key_problem, unknown, records_checked, attachments_checked)

    def _scan_for_verify(self) -> _ScanResult:
        header = self.header
        manifest = self.manifest or {}
        with self._path.open("rb") as handle:
            prefix = handle.read(len(MAGIC) + 1)
            if prefix != MAGIC + bytes((CONTAINER_VERSION,)):
                raise BundleFormatError("Container magic or version does not match")
            handle.seek(self._sections_end)
            record_hasher = hashlib.sha256()
            counts: Counter[str] = Counter()
            seqs: list[int] = []
            chain: str | None = None
            records_checked = 0
            for frame in self._iter_record_frames(handle):
                record_hasher.update(frame)
                record = _decode_json(frame[8:], "record")
                kind = _record_kind(record)
                records_checked += 1
                counts[kind] += 1
                seq = record.get("seq")
                if isinstance(seq, int) and not isinstance(seq, bool):
                    seqs.append(seq)
                record_chain = record.get("chain_hash") or record.get("chain")
                if isinstance(record_chain, str):
                    chain = record_chain
            attachments: list[tuple[str, int, str]] = []
            for entry in self._manifest_attachments():
                name = str(entry.get("name"))
                attachments.append(self._read_attachment(handle, name))
            footer = _read_json_frame(handle, FOOTER_MAX_BYTES, "footer")
            trailing = bool(handle.read(1))
        self._footer = footer
        return _ScanResult(
            header=header,
            manifest=manifest,
            footer=footer,
            counts=dict(counts),
            record_sha256=record_hasher.hexdigest(),
            seqs=tuple(seqs),
            chain=chain,
            attachments=tuple(attachments),
            trailing=trailing,
            records_checked=records_checked,
            attachments_checked=len(attachments),
        )

    def _read_attachment(self, handle: BinaryIO, name: str) -> tuple[str, int, str]:
        length = _read_u64(handle, "attachment")
        if length > ATTACHMENT_MAX_BYTES:
            raise BundleFormatError(f"attachment section is {length} bytes, over the {ATTACHMENT_MAX_BYTES} byte cap")
        hasher = hashlib.sha256()
        remaining = length
        while remaining:
            chunk = handle.read(min(_CHUNK_SIZE, remaining))
            if not chunk:
                raise BundleFormatError("Truncated attachment section")
            hasher.update(chunk)
            remaining -= len(chunk)
        return name, length, hasher.hexdigest()

    def _check_signatures(self, scan: _ScanResult) -> tuple[list[str], str | None]:
        problems: list[str] = []
        key_problem: str | None = None
        for section, label in ((scan.header, "header"), (scan.footer, "footer")):
            key_id = section.get("key_id")
            signature = section.get("signature")
            if not isinstance(key_id, str) or not isinstance(signature, str):
                problems.append(f"{label} signature missing")
                continue
            from trace_core.audit.signing import is_default_key

            if key_id == "hmac-v1" and is_default_key():
                problems.append(f"{label} is signed with the shipped default key")
                key_problem = "the shipped default signing key is active"
                continue
            if not verify_bytes(key_id, canonical_json(_signable(section)), signature):
                problems.append(f"{label} signature invalid")
                key_problem = f"{label} key {key_id} rejected"
        return problems, key_problem

    def _check_hashes(self, scan: _ScanResult) -> list[str]:
        problems: list[str] = []
        try:
            manifest = BundleManifest.from_dict(scan.manifest)
        except BundleFormatError as exc:
            return [str(exc)]
        if scan.header.get("manifest_sha256") != manifest_sha256(manifest):
            problems.append("Manifest hash mismatch")
        if scan.footer.get("records_sha256") != scan.record_sha256:
            problems.append("Record digest mismatch")
        if scan.header.get("profile") != scan.manifest.get("profile"):
            problems.append("Header and manifest profile mismatch")
        if bool(scan.header.get("subset")) != bool(scan.manifest.get("subset")):
            problems.append("Header and manifest subset mismatch")
        if scan.header.get("filters") != scan.manifest.get("filters"):
            problems.append("Header and manifest filters mismatch")
        if scan.header.get("profile_version") != scan.manifest.get("profile_version"):
            problems.append("Header and manifest profile version mismatch")
        if scan.header.get("created_at") != scan.manifest.get("created_at"):
            problems.append("Header and manifest created time mismatch")
        return problems

    def _check_counts(self, scan: _ScanResult) -> list[str]:
        problems: list[str] = []
        manifest_counts = self._manifest_counts()
        if scan.counts != manifest_counts:
            problems.append("Record counts do not match the manifest")
        if scan.footer.get("records") != manifest_counts:
            problems.append("Record counts do not match the footer")
        return problems

    def _check_sequences(self, scan: _ScanResult) -> list[str]:
        problems: list[str] = []
        first_seq = min(scan.seqs) if scan.seqs else None
        last_seq = max(scan.seqs) if scan.seqs else None
        if scan.footer.get("first_seq") != first_seq:
            problems.append("First sequence does not match the footer")
        if scan.footer.get("last_seq") != last_seq:
            problems.append("Last sequence does not match the footer")
        if scan.seqs and scan.footer.get("last_chain") != scan.chain:
            problems.append("Last chain does not match the footer")
        subset = bool(scan.header.get("subset") or scan.manifest.get("subset"))
        tip = scan.header.get("ledger_tip")
        if not subset and scan.seqs and isinstance(tip, dict):
            if tip.get("last_seq") != scan.footer.get("last_seq"):
                problems.append("Header ledger tip does not match the footer")
            if (
                tip.get("last_chain") is not None
                and scan.footer.get("last_chain") is not None
                and tip.get("last_chain") != scan.footer.get("last_chain")
            ):
                problems.append("Header ledger tip chain does not match the footer")
        return problems

    def _check_attachments(self, scan: _ScanResult) -> list[str]:
        problems: list[str] = []
        raw = scan.footer.get("attachments", [])
        if not isinstance(raw, list):
            raise BundleFormatError("Footer attachments must be a list")
        footer_attachments = [entry for entry in raw if isinstance(entry, dict)]
        by_name = {str(entry.get("name")): entry for entry in footer_attachments}
        manifest_names = [str(entry.get("name")) for entry in self._manifest_attachments()]
        if [str(entry.get("name")) for entry in footer_attachments] != manifest_names:
            problems.append("Attachment list does not match the manifest")
        for name, size, digest in scan.attachments:
            entry = by_name.get(name)
            if entry is None:
                problems.append(f"Attachment {name} missing from footer")
            elif entry.get("size") != size:
                problems.append(f"Attachment {name} size mismatch")
            elif entry.get("sha256") != digest:
                problems.append(f"Attachment {name} hash mismatch")
        return problems

    def _verdict(
        self,
        problems: list[str],
        key_problem: str | None,
        unknown: tuple[str, ...],
        records_checked: int,
        attachments_checked: int,
    ) -> BundleVerdict:
        manifest = self._manifest or {}
        profile = manifest.get("profile")
        return BundleVerdict(
            ok=not problems,
            profile=profile if isinstance(profile, str) else None,
            subset=bool(manifest.get("subset", False)),
            records_checked=records_checked,
            first_problem=problems[0] if problems else None,
            key_problem=key_problem,
            unknown_kinds=unknown,
            attachments_checked=attachments_checked,
        )

    def _verify_legacy(self) -> BundleVerdict:
        checked = 0
        try:
            for _record in legacy.iter_legacy(self._path):
                checked += 1
        except BundleError as exc:
            return BundleVerdict(
                ok=False,
                profile="legacy",
                subset=False,
                records_checked=checked,
                first_problem=str(exc),
            )
        return BundleVerdict(ok=True, profile="legacy", subset=False, records_checked=checked)

    def _require_entered(self) -> None:
        if not self._entered:
            raise BundleFormatError("Bundle reader is not open")

    def _manifest_entries(self, key: str) -> list[dict[str, Any]]:
        manifest = self._manifest
        if manifest is None:
            return []
        value = manifest.get(key, [])
        if not isinstance(value, list):
            raise BundleFormatError(f"Manifest {key} is not a list")
        entries: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                raise BundleFormatError(f"Manifest {key} entry is not an object")
            entries.append(item)
        return entries

    def _manifest_attachments(self) -> list[dict[str, Any]]:
        return self._manifest_entries("attachments")

    def _manifest_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self._manifest_entries("records"):
            kind = entry.get("kind")
            count = entry.get("count")
            if not isinstance(kind, str) or not isinstance(count, int):
                raise BundleFormatError("Manifest record entry is malformed")
            counts[kind] = count
        return counts

    def _record_total(self) -> int:
        return sum(self._manifest_counts().values())

    def _compression(self) -> str:
        header = self._header or {}
        compression = header.get("compression")
        if compression not in (COMPRESSION_NONE, COMPRESSION_GZIP):
            raise BundleUnsupportedError(f"Unsupported compression: {compression!r}")
        return str(compression)

    def _iter_record_frames(self, handle: BinaryIO) -> Iterator[bytes]:
        total = self._record_total()
        if self._compression() == COMPRESSION_NONE:
            for _index in range(total):
                length = _read_u64(handle, "record")
                if length > RECORD_MAX_BYTES:
                    raise BundleFormatError(f"record section is {length} bytes, over the {RECORD_MAX_BYTES} byte cap")
                raw = _read_exact(handle, length, "record")
                yield struct.pack("<Q", length) + raw
            return
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        buffered = b""
        produced = 0
        while not decompressor.eof:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                raise BundleFormatError("Truncated compressed record section")
            buffered += decompressor.decompress(chunk)
            while len(buffered) >= 8:
                length = struct.unpack("<Q", buffered[:8])[0]
                if length > RECORD_MAX_BYTES:
                    raise BundleFormatError(f"record section is {length} bytes, over the {RECORD_MAX_BYTES} byte cap")
                if len(buffered) < 8 + length:
                    break
                frame = buffered[: 8 + length]
                buffered = buffered[8 + length :]
                produced += 1
                if produced > total:
                    raise BundleFormatError("Record stream has more records than the manifest declares")
                yield frame
        if buffered:
            raise BundleFormatError("Record stream has bytes beyond the declared records")
        if produced != total:
            raise BundleFormatError("Record stream has fewer records than the manifest declares")
        if decompressor.unused_data:
            handle.seek(-len(decompressor.unused_data), os.SEEK_CUR)

    def _skip(self, handle: BinaryIO, size: int) -> None:
        if handle.tell() + size > self._file_size:
            raise BundleFormatError("Truncated attachment section")
        handle.seek(size, os.SEEK_CUR)

    def _scan_footer(self) -> dict[str, Any]:
        with self._path.open("rb") as handle:
            handle.seek(self._sections_end)
            for _frame in self._iter_record_frames(handle):
                pass
            for _entry in self._manifest_attachments():
                length = _read_u64(handle, "attachment")
                if length > ATTACHMENT_MAX_BYTES:
                    raise BundleFormatError(
                        f"attachment section is {length} bytes, over the {ATTACHMENT_MAX_BYTES} byte cap"
                    )
                self._skip(handle, length)
            return _read_json_frame(handle, FOOTER_MAX_BYTES, "footer")
