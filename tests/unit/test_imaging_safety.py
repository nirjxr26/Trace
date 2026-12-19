import hashlib
import json
from pathlib import Path
from typing import cast

import pytest

from tests.unit.imaging_helpers import _manager
from tests.unit.test_imaging_physical import FakeDeviceService, _case
from trace_core.devices import synthetic, win32
from trace_core.devices.domain import BootDiskRefusalError
from trace_core.devices.service import DeviceService
from trace_core.imaging import acquisition, safety
from trace_core.imaging.domain import (
    BlockerMode,
    ImagingDestinationError,
    ImagingInterruptedError,
    ImagingReadbackFailedError,
    ImagingSourceUnavailableError,
    ImagingState,
)
from trace_core.imaging.paths import operation_paths
from trace_core.imaging.service import ImagingService

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("system", "workspace", "error"),
    [(9, 2, BootDiskRefusalError), (0, 9, ImagingSourceUnavailableError), (None, 2, ImagingSourceUnavailableError)],
)
def test_unsafe_disk_mapping_is_refused(
    monkeypatch: pytest.MonkeyPatch, system: int | None, workspace: int, error: type[Exception]
) -> None:
    monkeypatch.setattr(safety.sys, "platform", "win32")
    monkeypatch.setattr(win32, "_system_volume_numbers", lambda: {"C:": system})
    monkeypatch.setattr(win32, "workspace_disk", lambda path: workspace)
    with pytest.raises(error):
        safety.require_separate_disks(r"\\.\PhysicalDrive9", "sqlite:///:memory:")


def test_direct_skips_only_protection(tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    devices = FakeDeviceService(str(source), 4096)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(_case(manager))
    checks: list[str] = []
    monkeypatch.setattr(acquisition, "require_separate_disks", lambda node, *args: checks.append(node))
    monkeypatch.setattr(devices, "_check", lambda *args: pytest.fail("protection probe"))
    monkeypatch.setattr(acquisition, "preflight_software_write_block", lambda node: pytest.fail("software setup"))
    completed = service.acquire(operation.id, str(source), allow_real_hardware=True, no_write_blocker=True)
    assert checks == [str(source)]
    assert devices.allowed == [True]
    assert completed.blocker_mode is BlockerMode.DIRECT
    assert completed.source_protection == "NOT_CHECKED"
    assert service.manifest_for(operation.id)["evidence_class"] == "DIRECT"
    assert service.verify_image(operation.id)


@pytest.mark.parametrize("field", ["operation_id", "blocker_mode", "partial_identity", "digest", "bad_regions"])
def test_tampered_checkpoint_cannot_resume(tmp_path: Path, temp_storage: Path, field: str) -> None:
    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2 * 1024 * 1024)
    op = service.reserve(_case(manager))
    paths = operation_paths(op.case_number, op.id)
    seen: list[int] = []
    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            op.id, str(source), progress=lambda done, total: seen.append(done), cancelled=lambda: bool(seen)
        )
    data = json.loads(paths.checkpoint.read_bytes())
    if field == "digest":
        paths.partial.write_bytes(bytes(seen[-1]))
        data[field] = hashlib.sha256(paths.partial.read_bytes()).hexdigest()
    elif field == "bad_regions":
        data[field] = [{"offset": 0, "length": 512, "cause": "fabricated"}]
    else:
        del data[field]
    paths.checkpoint.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ImagingDestinationError):
        service.acquire(op.id, str(source))
    assert paths.partial.exists()
    assert not paths.image.exists()


def test_verification_resumes_without_source_and_failed_recheck_supersedes_success(
    tmp_path: Path, temp_storage: Path
) -> None:
    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    op = service.reserve(_case(manager))
    phases: list[str] = []
    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            op.id,
            str(source),
            phase=lambda name, done, total: phases.append(name),
            cancelled=lambda: "verifying" in phases,
        )
    assert service.list_for_case(op.case_number)[0].state is ImagingState.VERIFYING
    source.unlink()
    assert service.acquire(op.id, str(source)).state is ImagingState.BYTE_VERIFIED
    assert service.verify_image(op.id)
    paths = operation_paths(op.case_number, op.id)
    paths.image.unlink()
    with pytest.raises(ImagingReadbackFailedError):
        service.verify_image(op.id)
    latest = service.latest_verification(op.id)
    assert latest is not None
    assert latest["outcome"] == "unreadable"
    assert latest["verified"] is False


def test_fallback_corruption_preserves_good_partial_and_proof(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from trace_core.imaging import destination
    from trace_core.imaging.domain import ImagingPublishError

    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    op = service.reserve(_case(manager))
    paths = operation_paths(op.case_number, op.id)

    def unsupported(*args: object) -> None:
        raise OSError(errno.ENOTSUP, "no links")

    def corrupt(stage: str, done: int, total: int) -> None:
        if stage == "verifying" and not done:
            paths.image.write_bytes(bytes(total))

    monkeypatch.setattr(destination.os, "link", unsupported)
    with pytest.raises(ImagingPublishError, match="changed during verification"):
        service.acquire(op.id, str(source), phase=corrupt)
    assert paths.partial.read_bytes() == source.read_bytes()
    assert destination.publication_journal(paths.image).is_file()
    assert service.list_for_case(op.case_number)[0].state is ImagingState.QUARANTINED


def test_recheck_rejects_replacement_after_readback(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.imaging import service as module

    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    op = service.acquire(service.reserve(_case(manager)).id, str(source))
    verify = module.verify_image_with_pieces

    def replace(image: Path, expected: int, digest: str) -> tuple[bool, tuple[str, ...], str | None, int]:
        result = verify(image, expected, digest)
        image.write_bytes(bytes(expected))
        return result

    monkeypatch.setattr(module, "verify_image_with_pieces", replace)
    with pytest.raises(ImagingReadbackFailedError, match="changed"):
        service.verify_image(op.id)
    latest = service.latest_verification(op.id)
    assert latest is not None
    assert latest["outcome"] == "changed"
    assert latest["verified"] is False


def test_cancel_before_sector_retry_keeps_output_empty() -> None:
    from io import BytesIO

    from trace_core.imaging.domain import ImagingMediaError
    from trace_core.imaging.stream import copy_raw_with_regions

    class BadSector(BytesIO):
        attempts = 0

        def read(self, size: int | None = -1, /) -> bytes:
            self.attempts += 1
            raise ImagingMediaError("bad sector")

    reader = BadSector()
    output = BytesIO()
    with pytest.raises(ImagingInterruptedError):
        copy_raw_with_regions(reader, output, 512, cancelled=lambda: reader.attempts > 0)
    assert reader.attempts == 1
    assert output.getvalue() == b""


def test_pending_chunked_seal_recovers_with_verified_operation_binding(tmp_path: Path, temp_storage: Path) -> None:
    from trace_core.core.errors import ValidationError
    from trace_core.core.sealed_stream import MAGIC
    from trace_core.imaging.vault import seal_file

    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=5 * 1024 * 1024)
    op = service.acquire(service.reserve(_case(manager)).id, str(source))
    paths = operation_paths(op.case_number, op.id)
    sealed = paths.image.with_name("image.raw.sealed")
    assert op.acquisition_sha256
    seal_file(paths.image, sealed, "test passphrase", op.acquisition_sha256)
    with sealed.open("rb") as handle:
        assert handle.read(len(MAGIC)) == MAGIC
    with pytest.raises(ValidationError):
        service.seal_image(op.id, "wrong passphrase")
    assert sealed.is_file()
    service.seal_image(op.id, "test passphrase")
    out = service.open_sealed_image(op.id, "test passphrase", tmp_path / "recovered.raw")
    assert out.read_bytes() == source.read_bytes()
