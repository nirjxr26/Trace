"""Manifest dataclasses for the bundle container."""

import hashlib
from dataclasses import dataclass
from typing import Any, TypeGuard

from trace_core.bundles.errors import BundleFormatError
from trace_core.bundles.spec import MANIFEST_FIELDS
from trace_core.core.canonical import canonical_json


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class ManifestRecord:
    kind: str
    version: int
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "version": self.version, "count": self.count}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManifestRecord":
        if set(data) != {"kind", "version", "count"}:
            raise BundleFormatError("Invalid manifest record entry")
        kind = data.get("kind")
        version = data.get("version")
        count = data.get("count")
        if not isinstance(kind, str) or not kind:
            raise BundleFormatError("Invalid manifest record entry")
        if not _is_int(version) or version < 0:
            raise BundleFormatError("Invalid manifest record entry")
        if not _is_int(count) or count < 0:
            raise BundleFormatError("Invalid manifest record entry")
        return cls(kind=kind, version=version, count=count)


@dataclass(frozen=True)
class ManifestAttachment:
    name: str
    media_type: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "media_type": self.media_type}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManifestAttachment":
        if set(data) != {"name", "media_type"}:
            raise BundleFormatError("Invalid manifest attachment entry")
        name = data.get("name")
        media_type = data.get("media_type")
        if not isinstance(name, str) or not name or not isinstance(media_type, str):
            raise BundleFormatError("Invalid manifest attachment entry")
        return cls(name=name, media_type=media_type)


@dataclass(frozen=True)
class BundleManifest:
    profile: str
    profile_version: int
    records: tuple[ManifestRecord, ...]
    attachments: tuple[ManifestAttachment, ...]
    subset: bool
    filters: dict[str, Any] | None
    app_version: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "profile_version": self.profile_version,
            "records": [record.to_dict() for record in self.records],
            "attachments": [attachment.to_dict() for attachment in self.attachments],
            "subset": self.subset,
            "filters": self.filters,
            "app_version": self.app_version,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BundleManifest":
        missing = [field for field in MANIFEST_FIELDS if field not in data]
        if missing:
            raise BundleFormatError(f"Manifest is missing required fields: {', '.join(missing)}")
        records_raw = data["records"]
        attachments_raw = data["attachments"]
        if not isinstance(records_raw, list) or not isinstance(attachments_raw, list):
            raise BundleFormatError("Manifest records and attachments must be lists")
        records: list[ManifestRecord] = []
        kinds: set[str] = set()
        for item in records_raw:
            if not isinstance(item, dict):
                raise BundleFormatError("Manifest record entry is not an object")
            record = ManifestRecord.from_dict(item)
            if record.kind in kinds:
                raise BundleFormatError(f"Manifest declares duplicate record kind {record.kind}")
            kinds.add(record.kind)
            records.append(record)
        attachments: list[ManifestAttachment] = []
        names: set[str] = set()
        for item in attachments_raw:
            if not isinstance(item, dict):
                raise BundleFormatError("Manifest attachment entry is not an object")
            attachment = ManifestAttachment.from_dict(item)
            if attachment.name in names:
                raise BundleFormatError(f"Manifest declares duplicate attachment {attachment.name}")
            names.add(attachment.name)
            attachments.append(attachment)
        profile = data["profile"]
        if not isinstance(profile, str) or not profile:
            raise BundleFormatError("Manifest profile must be a non-empty string")
        profile_version = data["profile_version"]
        if not _is_int(profile_version) or profile_version < 0:
            raise BundleFormatError("Manifest profile_version must be a non-negative integer")
        subset = data["subset"]
        if not isinstance(subset, bool):
            raise BundleFormatError("Manifest subset must be a boolean")
        filters = data["filters"]
        if filters is not None and not isinstance(filters, dict):
            raise BundleFormatError("Manifest filters must be an object or null")
        app_version = data["app_version"]
        created_at = data["created_at"]
        if not isinstance(app_version, str) or not isinstance(created_at, str):
            raise BundleFormatError("Manifest app_version and created_at must be strings")
        return cls(
            profile=profile,
            profile_version=profile_version,
            records=tuple(records),
            attachments=tuple(attachments),
            subset=subset,
            filters=filters,
            app_version=app_version,
            created_at=created_at,
        )


def manifest_sha256(manifest: BundleManifest) -> str:
    return hashlib.sha256(canonical_json(manifest.to_dict())).hexdigest()
