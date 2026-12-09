"""Manifest dataclasses for the bundle container."""

import hashlib
from dataclasses import dataclass
from typing import Any

from trace_core.bundles.errors import BundleFormatError
from trace_core.core.canonical import canonical_json


@dataclass(frozen=True)
class ManifestRecord:
    kind: str
    version: int
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "version": self.version, "count": self.count}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManifestRecord":
        try:
            return cls(kind=str(data["kind"]), version=int(data["version"]), count=int(data["count"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise BundleFormatError("Invalid manifest record entry") from exc


@dataclass(frozen=True)
class ManifestAttachment:
    name: str
    media_type: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "media_type": self.media_type}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManifestAttachment":
        try:
            return cls(name=str(data["name"]), media_type=str(data["media_type"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise BundleFormatError("Invalid manifest attachment entry") from exc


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
        try:
            records_raw = data.get("records", [])
            attachments_raw = data.get("attachments", [])
            if not isinstance(records_raw, list) or not isinstance(attachments_raw, list):
                raise BundleFormatError("Manifest records and attachments must be lists")
            records: list[ManifestRecord] = []
            for item in records_raw:
                if not isinstance(item, dict):
                    raise BundleFormatError("Manifest record entry is not an object")
                records.append(ManifestRecord.from_dict(item))
            attachments: list[ManifestAttachment] = []
            for item in attachments_raw:
                if not isinstance(item, dict):
                    raise BundleFormatError("Manifest attachment entry is not an object")
                attachments.append(ManifestAttachment.from_dict(item))
            subset = data["subset"]
            if not isinstance(subset, bool):
                raise BundleFormatError("Manifest subset must be a boolean")
            filters = data.get("filters")
            if filters is not None and not isinstance(filters, dict):
                raise BundleFormatError("Manifest filters must be an object or null")
            return cls(
                profile=str(data["profile"]),
                profile_version=int(data["profile_version"]),
                records=tuple(records),
                attachments=tuple(attachments),
                subset=subset,
                filters=filters,
                app_version=str(data["app_version"]),
                created_at=str(data["created_at"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BundleFormatError("Invalid manifest") from exc


def manifest_sha256(manifest: BundleManifest) -> str:
    return hashlib.sha256(canonical_json(manifest.to_dict())).hexdigest()
