import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from trace_core.updates.domain import KnownChannel

MAX_MANIFEST_BYTES = 1_048_576
# Ed25519 needs the whole message in memory, so this cap is the memory bound.
# A release publishes a wheel plus an sdist; 10 GiB only made the happy path OOM-prone.
MAX_ARTIFACT_BYTES = 512 * 1_048_576
VERSION_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+([._-][a-zA-Z0-9]+)*(\+[a-zA-Z0-9._-]+)?$"
VERSION_MAX_LENGTH = 64
_MAX_ERROR_DETAILS = 5

PLATFORM_ALIASES: dict[str, str] = {"win32": "windows", "linux": "linux", "darwin": "macos"}
ARCH_ALIASES: dict[str, str] = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}
PLATFORM_VALUES = tuple(dict.fromkeys(PLATFORM_ALIASES.values()))
ARCH_VALUES = tuple(dict.fromkeys(ARCH_ALIASES.values()))
_PLATFORM_PATTERN = rf"^({'|'.join(PLATFORM_VALUES)})$"
_ARCH_PATTERN = rf"^({'|'.join(ARCH_VALUES)})$"


class ManifestArtifact(BaseModel):
    filename: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]*$", max_length=255)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=1, le=MAX_ARTIFACT_BYTES)
    signature: str | None = None
    signing_key_id: str | None = None
    platform: str | None = Field(default=None, pattern=_PLATFORM_PATTERN)
    arch: str | None = Field(default=None, pattern=_ARCH_PATTERN)


class ReleaseManifest(BaseModel):
    schema_: int = Field(alias="schema", ge=1)
    product: str = Field(min_length=1, max_length=64)
    channel: KnownChannel
    version: str = Field(pattern=VERSION_PATTERN, max_length=VERSION_MAX_LENGTH)
    release_id: str = Field(min_length=1, max_length=64)
    published_at: str | None = None
    minimum_supported_version: str | None = Field(
        default=None, min_length=1, max_length=VERSION_MAX_LENGTH, pattern=VERSION_PATTERN
    )
    security_update: bool
    restart_required: bool
    notes: str | None = Field(default=None, max_length=2000)
    manifest_signature: str
    signing_key_id: str
    schema_min: int | None = None
    schema_target: int | None = None
    backup_required: bool = False
    backup_waiver: str | None = None
    artifacts: dict[str, ManifestArtifact]

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _schema_range_both_or_neither(self) -> "ReleaseManifest":
        if not schema_range_declared(self.schema_min, self.schema_target):
            raise ValueError("schema_min and schema_target must both be declared or both absent")
        if any((artifact.platform is None) != (artifact.arch is None) for artifact in self.artifacts.values()):
            raise ValueError("artifact platform and arch must both be declared or both absent")
        return self


def schema_range_declared(schema_min: int | None, schema_target: int | None) -> bool:
    return (schema_min is None) == (schema_target is None)


def _validate(data: dict[str, Any]) -> ReleaseManifest:
    from trace_core.updates.errors import UpdateVerificationError

    try:
        return ReleaseManifest.model_validate(data)
    except ValidationError as e:
        all_errs = e.errors()
        errs = all_errs[:_MAX_ERROR_DETAILS]
        details = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in errs)
        if len(all_errs) > _MAX_ERROR_DETAILS:
            details += f"; +{len(all_errs) - _MAX_ERROR_DETAILS} more"
        raise UpdateVerificationError(f"invalid manifest: {details}") from e


def _parse_bytes(data: bytes) -> ReleaseManifest:
    from trace_core.updates.errors import UpdateVerificationError

    if len(data) > MAX_MANIFEST_BYTES:
        raise UpdateVerificationError("manifest too large")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except ValueError as e:
        raise UpdateVerificationError(f"unreadable manifest: {e}") from e
    return _validate(parsed)


def load_manifest(path: str | Path) -> ReleaseManifest:
    from trace_core.updates.errors import UpdateVerificationError

    p = Path(path)
    try:
        if p.stat().st_size > MAX_MANIFEST_BYTES:
            raise UpdateVerificationError("manifest too large")
        data = p.read_bytes()
    except OSError as e:
        raise UpdateVerificationError(f"unreadable manifest: {e}") from e
    return _parse_bytes(data)


def load_manifest_dict(data: dict[str, Any]) -> ReleaseManifest:
    return _validate(data)


def load_manifest_bytes(data: bytes) -> ReleaseManifest:
    return _parse_bytes(data)
