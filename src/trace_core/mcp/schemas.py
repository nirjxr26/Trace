import re
from datetime import datetime
from typing import Annotated, Any, ClassVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from trace_core.mcp.constants import (
    CONFIRM_MIGRATE,
    CONFIRM_OVERWRITE,
    CONFIRM_RECOVERY,
    CONFIRM_UNINSTALL,
)
from trace_core.mcp.errors import ToolFailure

_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.IGNORECASE)

Identifier = Annotated[str, Field(min_length=1, max_length=200)]
CaseNumber = Annotated[str, Field(min_length=1, max_length=100)]
NameText = Annotated[str, Field(min_length=1, max_length=255)]
ShortText = Annotated[str | None, Field(max_length=255)]
Search = Annotated[str | None, Field(max_length=200)]
Description = Annotated[str | None, Field(max_length=10000)]
Notes = Annotated[str | None, Field(max_length=50000)]
TagsValue = Annotated[list[str], Field(max_length=50)]
Tags = Annotated[list[str] | None, Field(max_length=50)]
Reason = Annotated[str, Field(max_length=2000)]
RequiredReason = Annotated[str, Field(min_length=1, max_length=2000)]
Limit = Annotated[int, Field(ge=1, le=200)]
Offset = Annotated[int, Field(ge=0)]
Seq = Annotated[int, Field(ge=1)]
Detail = Annotated[str, Field(pattern="^(summary|full)$")]
Kind = Annotated[str, Field(pattern="^(all|FILE|OS)$")]
Serial = Annotated[str, Field(min_length=1, max_length=255)]
Node = Annotated[str, Field(min_length=1, max_length=4096)]
HistoryLimit = Annotated[int, Field(ge=1, le=50)]
LinkLimit = Annotated[int, Field(ge=1, le=100)]
_CONFIRM_MAX = 64
ConfirmValue = Annotated[str, Field(min_length=1, max_length=_CONFIRM_MAX)]
ConfirmText = Annotated[str | None, Field(max_length=_CONFIRM_MAX)]
TargetVersion = Annotated[str, Field(min_length=1, max_length=64)]
KeyLabel = Annotated[str, Field(min_length=1, max_length=64)]
KeyConfirm = Annotated[str, Field(min_length=1, max_length=128)]
BundleFilename = Annotated[str, Field(min_length=1, max_length=128)]
ExportConfirm = Annotated[str | None, Field(max_length=128)]


def _known_profile(value: str) -> str:
    from trace_core.bundles.profiles import PROFILES

    if value not in PROFILES:
        raise ValueError(f"unknown profile; expected one of: {', '.join(sorted(PROFILES))}")
    return value


ExportProfile = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_known_profile)]
ExportFormat = Annotated[str, Field(pattern="^(bundle|legacy|jsonl|json|csv|html)$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DeviceLinksArgs(StrictModel):
    case_number: CaseNumber | None = None
    node: Node | None = None
    limit: LinkLimit = 100

    @model_validator(mode="after")
    def exactly_one(self) -> "DeviceLinksArgs":
        if (self.case_number is None) == (self.node is None):
            raise ValueError("Provide exactly one of case_number or node.")
        return self


class CaseCreateArgs(StrictModel):
    title: NameText
    lead_examiner: NameText
    number: CaseNumber | None = None
    description: Description = None
    notes: Notes = None
    tags: TagsValue = Field(default_factory=list)
    confirm: str | None = None

    @model_validator(mode="after")
    def confirm_number(self) -> "CaseCreateArgs":
        if self.number is not None and self.confirm != self.number:
            raise ValueError("confirm must repeat the requested case number.")
        return self


class CaseUpdateArgs(StrictModel):
    identifier: Identifier
    title: NameText | None = None
    lead_examiner: NameText | None = None
    description: Description = None
    notes: Notes = None
    tags: Tags = None
    reason: Reason = ""


class CaseReviewArgs(StrictModel):
    identifier: Identifier
    resume: bool = False
    reason: Reason = ""


class IdentifierConfirmArgs(StrictModel):
    identifier: Identifier
    confirm: Identifier

    @model_validator(mode="after")
    def confirm_identifier(self) -> "IdentifierConfirmArgs":
        if self.confirm != self.identifier:
            raise ValueError("confirm must repeat the case number or UUID.")
        return self


class CaseCloseArgs(IdentifierConfirmArgs):
    reason: RequiredReason


class CaseDeleteArgs(IdentifierConfirmArgs):
    pass


class DeviceMutationArgs(StrictModel):
    node: Node
    case_number: CaseNumber
    label: ShortText = None
    confirm: str | None = None

    @model_validator(mode="after")
    def confirm_case(self) -> "DeviceMutationArgs":
        if self.confirm != self.case_number:
            raise ValueError("confirm must repeat the case number.")
        return self


def _safe_bundle_name(value: str) -> str:
    if not _FILENAME_RE.fullmatch(value) or value.endswith(("..", ".")):
        raise ValueError("filename must be a simple file name without separators or traversal.")
    if _WINDOWS_RESERVED_RE.fullmatch(value):
        raise ValueError("filename must not be a Windows reserved device name.")
    return value


def is_safe_bundle_name(value: str) -> bool:
    try:
        _safe_bundle_name(value)
    except ValueError:
        return False
    return True


class BundleArgs(StrictModel):
    filename: BundleFilename

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        return _safe_bundle_name(value)


class OverwriteConfirmArgs(BundleArgs):
    overwrite: bool = False
    confirm: ConfirmText = None

    @model_validator(mode="after")
    def confirm_overwrite(self) -> "OverwriteConfirmArgs":
        if self.overwrite and self.confirm != CONFIRM_OVERWRITE:
            raise ValueError(f"confirm must be '{CONFIRM_OVERWRITE}' when overwrite is true.")
        return self


class AuditExportArgs(OverwriteConfirmArgs):
    encrypt: bool = False


class AuditDecryptArgs(OverwriteConfirmArgs):
    pass


class ExportFilters(StrictModel):
    case_number: CaseNumber | None = None
    action: ShortText = None
    actor: ShortText = None
    device_serial: ShortText = None
    since: datetime | None = None
    until: datetime | None = None
    from_seq: Seq | None = None
    to_seq: Seq | None = None

    @field_validator("since", "until")
    @classmethod
    def timezone_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("must be timezone-aware")
        return value


class ExportOverwriteArgs(BundleArgs):
    overwrite: bool = False
    confirm: ExportConfirm = None

    @model_validator(mode="after")
    def confirm_overwrite(self) -> "ExportOverwriteArgs":
        if self.overwrite and self.confirm != self.filename:
            raise ValueError("confirm must repeat filename when overwrite is true.")
        return self


class ExportCreateArgs(ExportOverwriteArgs):
    profile: ExportProfile = "audit-full"
    format: ExportFormat = "bundle"
    filters: ExportFilters | None = None
    encrypt: bool = False
    gzip: bool = False
    include_artifacts: bool = False


class ExportDecryptArgs(ExportOverwriteArgs):
    pass


class ExportVerifyArgs(StrictModel):
    path: BundleFilename

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return _safe_bundle_name(value)


class KeyArgs(StrictModel):
    label: KeyLabel = "default"
    confirm: str | None = None


class KeyRotateArgs(KeyArgs):
    confirm: KeyConfirm


class UpdateInstallArgs(StrictModel):
    target_version: TargetVersion
    confirm: ConfirmValue

    @model_validator(mode="after")
    def confirm_target(self) -> "UpdateInstallArgs":
        if self.confirm != self.target_version:
            raise ValueError("confirm must repeat target_version.")
        return self


class ConfirmArgs(StrictModel):
    confirm: ConfirmValue


class ConfirmedArgs(ConfirmArgs):
    expected: ClassVar[str]

    @field_validator("confirm")
    @classmethod
    def check(cls, value: str) -> str:
        if value != cls.expected:
            raise ValueError(f"confirm must be '{cls.expected}'.")
        return value


class UninstallArgs(ConfirmedArgs):
    expected: ClassVar[str] = CONFIRM_UNINSTALL


class RecoveryArgs(ConfirmedArgs):
    expected: ClassVar[str] = CONFIRM_RECOVERY


class DbMigrateArgs(ConfirmedArgs):
    expected: ClassVar[str] = CONFIRM_MIGRATE


def checked[StrictT: StrictModel](model: type[StrictT], values: dict[str, Any]) -> StrictT:
    try:
        return model.model_validate(values)
    except ValidationError as exc:
        fields = [str(err["loc"][0]) for err in exc.errors() if err["loc"]]
        named = ", ".join(dict.fromkeys(fields[:5]))
        message = f"The tool arguments are invalid: {named}." if named else "The tool arguments are invalid."
        raise ToolFailure("VALIDATION", message) from exc
