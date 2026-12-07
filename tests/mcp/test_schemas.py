import pytest
from pydantic import TypeAdapter, ValidationError

from trace_core.mcp.schemas import (
    AuditExportArgs,
    BundleFilename,
    CaseCreateArgs,
    DeviceLinksArgs,
    Limit,
    UninstallArgs,
)


def test_limit_bounds() -> None:
    adapter = TypeAdapter(Limit)
    with pytest.raises(ValidationError):
        adapter.validate_python(0)
    with pytest.raises(ValidationError):
        adapter.validate_python(201)


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        CaseCreateArgs.model_validate({"title": "x", "lead_examiner": "y", "actor": "admin"})


def test_device_links_requires_exactly_one_target() -> None:
    with pytest.raises(ValidationError):
        DeviceLinksArgs()
    with pytest.raises(ValidationError):
        DeviceLinksArgs(case_number="2026-CR-0001", node="/dev/sda")


def test_bundle_filename_bounds() -> None:
    adapter = TypeAdapter(BundleFilename)
    with pytest.raises(ValidationError):
        adapter.validate_python("")
    with pytest.raises(ValidationError):
        adapter.validate_python("x" * 129)


def test_bundle_filename_rejects_traversal() -> None:
    with pytest.raises(ValidationError):
        AuditExportArgs(filename="../secret.jsonl")
    with pytest.raises(ValidationError):
        AuditExportArgs(filename="/tmp/bundle.jsonl")


def test_uninstall_confirmation() -> None:
    with pytest.raises(ValidationError):
        UninstallArgs(confirm="yes")
    assert UninstallArgs(confirm="UNINSTALL").confirm == "UNINSTALL"
