import hashlib
import json
from pathlib import Path
from typing import cast

import pytest
from textual.binding import Binding
from typer.testing import CliRunner

from tests.unit.imaging_helpers import _manager
from trace_core.audit.domain import AuditAction
from trace_core.audit.dto import AuditFilterDto
from trace_core.audit.service import AuditService
from trace_core.cases.dto import CaseCreateDto
from trace_core.cases.service import CaseService
from trace_core.cli.main import app
from trace_core.core.clock import now_utc
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.errors import AuthorizationError, ValidationError
from trace_core.devices import synthetic
from trace_core.devices.domain import (
    DeviceFingerprint,
    DeviceInfo,
    DeviceInspection,
    DeviceInterface,
    DeviceKind,
    GateCheck,
    ObservedSerial,
    ProtectionCheck,
    ProtectionEvidence,
    WpVerdict,
)
from trace_core.devices.service import DeviceService
from trace_core.imaging.domain import (
    BlockerMode,
    ImagingDestinationError,
    ImagingInterruptedError,
    ImagingMediaError,
    ImagingState,
)
from trace_core.imaging.service import ImagingService
from trace_core.imaging.source import FileSource
from trace_core.imaging.stream import PIECE_SIZE, copy_raw
from trace_core.tui.app import TAB_HINTS
from trace_core.tui.screens.imaging import ImagingView

pytestmark = pytest.mark.unit

NODE = r"\\.\PhysicalDrive9"
SERIAL = "PHYSICAL-9"


@pytest.fixture
def separate_disks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trace_core.imaging.acquisition.require_separate_disks", lambda *args: None)


class FakeDeviceService:
    def __init__(self, node: str, size: int) -> None:
        self.node = node
        self.size = size
        self.allowed: list[bool] = []

    def list_devices(self) -> list[DeviceInfo]:
        return [
            DeviceInfo(
                node=self.node,
                kind=DeviceKind.OS,
                requires_real_hardware_opt_in=True,
                size_bytes=self.size,
                model_hint="Fake disk",
            )
        ]

    def _inspect(self, device: DeviceInfo, *, imaging: bool) -> DeviceInspection:
        return self.inspect_device(device.node, allow_real_hardware=imaging)

    def _check(self, device: DeviceInfo, inspection: DeviceInspection) -> GateCheck:
        return self.check_device(device.node, inspection=inspection, allow_real_hardware=True)

    def inspect_device(self, node: str, *, allow_real_hardware: bool = False) -> DeviceInspection:
        self.allowed.append(allow_real_hardware)
        if not allow_real_hardware:
            raise AuthorizationError("real hardware opt-in required")
        return DeviceInspection(
            device=self.list_devices()[0],
            fingerprint=DeviceFingerprint(
                serial=ObservedSerial(value=SERIAL),
                model="Fake disk",
                capacity_bytes=self.size,
                interface=DeviceInterface.SCSI,
                source="os",
            ),
            inspected_at=now_utc(),
        )

    def check_device(self, node: str, *, inspection, allow_real_hardware: bool = False) -> GateCheck:
        self.allowed.append(allow_real_hardware)
        if not allow_real_hardware:
            raise AuthorizationError("real hardware opt-in required")
        return GateCheck(
            verdict=WpVerdict.READ_ONLY,
            evidence=ProtectionEvidence(
                platform="windows",
                checks=(ProtectionCheck(name="ioctl_is_writable", result="False"),),
                adapter_version="fake-physical-v1",
                checked_at=now_utc(),
            ),
            checked_at=now_utc(),
        )


def _case(manager: DatabaseSessionManager) -> str:
    return CaseService(manager).create_case(CaseCreateDto(title="Imaging", lead_examiner="Examiner")).number


def _image_path(root: Path, operation: object) -> Path:
    relpath = getattr(operation, "image_relpath")
    assert relpath is not None
    return root / relpath


def _manifest_path(root: Path, operation: object) -> Path:
    relpath = getattr(operation, "manifest_relpath")
    assert relpath is not None
    return root / relpath


def test_copy_raw_resumes_at_offset() -> None:
    data = b"0123456789" * 1000
    source = data[2000:]
    destination = bytearray(data[:2000])

    from io import BytesIO

    count, digest = copy_raw(BytesIO(source), BytesIO(destination), len(data), offset=2000)

    assert count == len(source)
    assert digest == hashlib.sha256(source).hexdigest()


def test_copy_raw_raises_interrupted_on_cancel() -> None:
    from io import BytesIO

    with pytest.raises(ImagingInterruptedError, match="cancelled"):
        copy_raw(BytesIO(b"abc"), BytesIO(), 3, cancelled=lambda: True)


@pytest.mark.usefixtures("separate_disks")
def test_physical_requires_explicit_opt_in(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)

    with pytest.raises(AuthorizationError):
        service.acquire(operation.id, str(source))

    assert devices.allowed == []
    assert service.list_for_case(number)[0].state is ImagingState.PREPARING


@pytest.mark.usefixtures("separate_disks")
def test_physical_acquire_produces_byte_verified_image(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)

    completed = service.acquire(operation.id, str(source), allow_real_hardware=True)

    assert completed.state is ImagingState.BYTE_VERIFIED
    assert completed.source_kind is not None
    assert completed.source_kind.value == "OS"
    assert devices.allowed
    assert all(devices.allowed)
    image = _image_path(temp_storage, completed)
    assert image.read_bytes() == source.read_bytes()
    actions = [
        event.action for event in AuditService(manager).list_events(AuditFilterDto(case_number=number, limit=20))
    ]
    assert AuditAction.IMAGING_STARTED in actions
    assert AuditAction.IMAGING_COMPLETED in actions


@pytest.mark.usefixtures("separate_disks")
def test_interrupted_physical_acquisition_resumes(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=1024 * 1024 + 1024)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)
    position = {"done": 0}

    def progress(done: int, total: int) -> None:
        position["done"] = done

    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            operation.id,
            str(source),
            allow_real_hardware=True,
            progress=progress,
            cancelled=lambda: position["done"] >= 1024 * 1024,
        )

    interrupted = service.list_for_case(number)[0]
    assert interrupted.state is ImagingState.INTERRUPTED
    assert position["done"] >= 1024 * 1024

    completed = service.acquire(interrupted.id, str(source), allow_real_hardware=True)

    assert completed.state is ImagingState.BYTE_VERIFIED
    assert completed.copied_bytes == source.stat().st_size
    image = _image_path(temp_storage, completed)
    assert image.read_bytes() == source.read_bytes()


@pytest.mark.usefixtures("separate_disks")
def test_resume_refuses_a_checkpoint_without_file_identity(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=1024 * 1024 + 1024)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)
    position = {"done": 0}

    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            operation.id,
            str(source),
            allow_real_hardware=True,
            progress=lambda done, _: position.update(done=done),
            cancelled=lambda: position["done"] >= 1024 * 1024,
        )

    checkpoint = next(temp_storage.rglob("image.partial.checkpoint.json"))
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    payload.pop("partial_identity")
    checkpoint.write_text(json.dumps(payload), encoding="utf-8")
    before = checkpoint.read_bytes()

    with pytest.raises(ImagingDestinationError, match="no file identity"):
        service.acquire(operation.id, str(source), allow_real_hardware=True)
    assert checkpoint.read_bytes() == before


@pytest.mark.usefixtures("separate_disks")
def test_resume_validation_reports_progress_and_stops_on_cancel(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=1024 * 1024 + 1024)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)
    position = {"done": 0}

    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            operation.id,
            str(source),
            allow_real_hardware=True,
            progress=lambda done, _: position.update(done=done),
            cancelled=lambda: position["done"] >= 1024 * 1024,
        )

    interrupted = service.list_for_case(number)[0]
    checkpoint = next(temp_storage.rglob("image.partial.checkpoint.json"))
    before = checkpoint.read_bytes()
    seen: list[tuple[int, int]] = []

    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            interrupted.id,
            str(source),
            allow_real_hardware=True,
            validating=lambda done, total: seen.append((done, total)),
            cancelled=lambda: bool(seen),
        )

    assert seen
    assert seen[-1][1] == json.loads(checkpoint.read_text(encoding="utf-8"))["offset"]
    assert checkpoint.read_bytes() == before
    assert service.list_for_case(number)[0].state is ImagingState.INTERRUPTED


@pytest.mark.usefixtures("separate_disks")
def test_acquiring_state_recovers_after_verification_mark_failure(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)
    original = ImagingService._mark_verifying
    attempts = {"count": 0}

    def fail_once(self, *args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("database unavailable")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ImagingService, "_mark_verifying", fail_once)
    with pytest.raises(RuntimeError, match="database unavailable"):
        service.acquire(operation.id, str(source), allow_real_hardware=True)

    assert service.list_for_case(number)[0].state is ImagingState.ACQUIRING
    monkeypatch.setattr(ImagingService, "_mark_verifying", original)
    completed = service.acquire(operation.id, str(source), allow_real_hardware=True)

    assert completed.state is ImagingState.BYTE_VERIFIED
    assert _image_path(temp_storage, completed).read_bytes() == source.read_bytes()


def test_cli_physical_flag_reaches_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    seen: dict[str, object] = {}

    def fake_acquire(self, operation_id, source_node, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            id=operation_id,
            acquisition_sha256="a" * 64,
            copied_bytes=0,
            image_relpath="x",
            manifest_relpath="y",
            blocker_mode=BlockerMode.NONE,
        )

    monkeypatch.setattr(ImagingService, "acquire", fake_acquire)
    result = CliRunner().invoke(
        app,
        ["case", "imaging-acquire", "00000000-0000-0000-0000-000000000001", "--source", NODE, "--physical", "--yes"],
    )

    assert result.exit_code == 0
    assert seen.get("allow_real_hardware") is True
    assert seen.get("attest_hardware_write_block") is False


def test_cli_hardware_write_block_flag_reaches_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    seen: dict[str, object] = {}

    def fake_acquire(self, operation_id, source_node, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            id=operation_id,
            acquisition_sha256="a" * 64,
            copied_bytes=0,
            image_relpath="x",
            manifest_relpath="y",
            blocker_mode=BlockerMode.NONE,
        )

    monkeypatch.setattr(ImagingService, "acquire", fake_acquire)
    result = CliRunner().invoke(
        app,
        [
            "case",
            "imaging-acquire",
            "00000000-0000-0000-0000-000000000001",
            "--source",
            NODE,
            "--physical",
            "--hardware-write-block",
            "--yes",
        ],
    )

    assert result.exit_code == 0
    assert seen.get("attest_hardware_write_block") is True


@pytest.mark.usefixtures("separate_disks")
def test_verification_detects_image_corruption(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.reserve(number)
    completed = service.acquire(operation.id, str(source), allow_real_hardware=True)

    assert service.verify_image(completed.id) is True

    image = _image_path(temp_storage, completed)
    with image.open("r+b") as handle:
        handle.seek(0)
        handle.write(b"X")

    assert service.verify_image(completed.id) is False


@pytest.mark.usefixtures("separate_disks")
def test_cli_verify_reports_a_corrupted_image(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    devices = FakeDeviceService(str(source), source.stat().st_size)
    service = ImagingService(manager, device_service=cast(DeviceService, devices))
    operation = service.acquire(service.reserve(number).id, str(source), allow_real_hardware=True)
    monkeypatch.setattr("trace_core.core.service.db_manager", manager)
    image = _image_path(temp_storage, operation)
    with image.open("r+b") as handle:
        handle.seek(0)
        handle.write(b"X")

    result = CliRunner().invoke(app, ["case", "imaging-verify", str(operation.id)])

    assert result.exit_code != 0
    assert "Verification Failed" in result.stdout


def test_tui_advertises_physical_acquire_binding() -> None:
    keys = {str(binding.key) for binding in ImagingView.BINDINGS if isinstance(binding, Binding)}
    assert "p" in keys
    assert "v" in keys
    assert ("Ctrl+P", "Commands") in TAB_HINTS["imaging"]


def test_manifest_carries_raw_format_and_piecewise_hashes(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=PIECE_SIZE + 1024)
    service = ImagingService(manager)
    completed = service.acquire(service.reserve(number).id, str(source))

    assert completed.state is ImagingState.BYTE_VERIFIED
    manifest_path = _manifest_path(temp_storage, completed)
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["format"] == "RAW"
    assert payload["manifest_version"] == "trace-imaging-manifest-v1"
    assert payload["piecewise"]["algorithm"] == "SHA-256"
    assert payload["piecewise"]["chunk_size"] == PIECE_SIZE
    assert payload["piecewise"]["count"] == 2
    raw = source.read_bytes()
    assert payload["piecewise"]["hashes"] == [
        hashlib.sha256(raw[:PIECE_SIZE]).hexdigest(),
        hashlib.sha256(raw[PIECE_SIZE:]).hexdigest(),
    ]


def test_tampered_piecewise_hash_fails_reverification(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=PIECE_SIZE + 1024)
    service = ImagingService(manager)
    completed = service.acquire(service.reserve(number).id, str(source))
    manifest_path = _manifest_path(temp_storage, completed)
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["piecewise"]["hashes"][0] = "0" * 64
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")

    assert service.verify_image(completed.id) is False


def test_bad_region_is_zero_filled_and_recorded(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2 * 1024 * 1024)
    service = ImagingService(manager)
    original = FileSource.read

    def fail_second(self: FileSource, size: int) -> bytes:
        assert self._handle is not None
        if 1024 * 1024 <= self._handle.tell() < 2 * 1024 * 1024:
            raise ImagingMediaError("simulated bad sector")
        return original(self, size)

    monkeypatch.setattr(FileSource, "read", fail_second)
    completed = service.acquire(service.reserve(number).id, str(source))

    assert completed.state is ImagingState.BYTE_VERIFIED
    manifest_path = _manifest_path(temp_storage, completed)
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(payload["bad_regions"]) == 1
    assert payload["bad_regions"][0]["offset"] == 1024 * 1024
    assert payload["bad_regions"][0]["length"] == 1024 * 1024
    image = _image_path(temp_storage, completed).read_bytes()
    assert image[: 1024 * 1024] == source.read_bytes()[: 1024 * 1024]
    assert image[1024 * 1024 :] == b"\0" * (1024 * 1024)


def test_bad_region_does_not_shift_later_source_bytes(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=3 * 1024 * 1024)
    service = ImagingService(manager)
    original = FileSource.read

    def fail_second(self: FileSource, size: int) -> bytes:
        assert self._handle is not None
        if 1024 * 1024 <= self._handle.tell() < 2 * 1024 * 1024:
            raise ImagingMediaError("simulated bad sector")
        return original(self, size)

    monkeypatch.setattr(FileSource, "read", fail_second)
    completed = service.acquire(service.reserve(number).id, str(source))
    image = _image_path(temp_storage, completed).read_bytes()
    original_bytes = source.read_bytes()
    assert image[: 1024 * 1024] == original_bytes[: 1024 * 1024]
    assert image[1024 * 1024 : 2 * 1024 * 1024] == b"\0" * (1024 * 1024)
    assert image[2 * 1024 * 1024 :] == original_bytes[2 * 1024 * 1024 :]


def test_sealed_image_roundtrip_and_wrong_passphrase(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    service = ImagingService(manager)
    completed = service.acquire(service.reserve(number).id, str(source))

    encryption = service.seal_image(completed.id, "correct-passphrase")
    sealed_path = temp_storage / encryption.sealed_relpath
    assert sealed_path.is_file()

    with pytest.raises(ImagingDestinationError, match="already sealed"):
        service.seal_image(completed.id, "another-passphrase")
    assert sealed_path.is_file()

    out = tmp_path / "unsealed.raw"
    service.open_sealed_image(completed.id, "correct-passphrase", out)
    assert out.read_bytes() == source.read_bytes()

    with pytest.raises(ValidationError, match="wrong passphrase or corrupted"):
        service.open_sealed_image(completed.id, "wrong-passphrase", tmp_path / "wrong.raw")


def test_seal_refuses_image_changed_after_verification(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    service = ImagingService(manager)
    completed = service.acquire(service.reserve(number).id, str(source))
    image = _image_path(temp_storage, completed)
    with image.open("r+b") as handle:
        handle.seek(0)
        handle.write(b"X")

    with pytest.raises(ValidationError, match="changed before it could be sealed"):
        service.seal_image(completed.id, "passphrase")

    assert not (image.parent / "image.raw.sealed").exists()
    assert not (image.parent / "seal.json").exists()


def test_verify_recovery_keeps_bad_regions(tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2 * 1024 * 1024)
    service = ImagingService(manager)
    original = FileSource.read

    def fail_second(self: FileSource, size: int) -> bytes:
        assert self._handle is not None
        if 1024 * 1024 <= self._handle.tell() < 2 * 1024 * 1024:
            raise ImagingMediaError("simulated bad sector")
        return original(self, size)

    monkeypatch.setattr(FileSource, "read", fail_second)
    original_verify = ImagingService._verify_and_publish
    attempts = {"count": 0}

    def fail_once(self, *args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("verification unavailable")
        return original_verify(self, *args, **kwargs)

    monkeypatch.setattr(ImagingService, "_verify_and_publish", fail_once)
    operation = service.reserve(number)
    with pytest.raises(RuntimeError, match="verification unavailable"):
        service.acquire(operation.id, str(source))

    interrupted = service.list_for_case(number)[0]
    assert interrupted.state is ImagingState.VERIFYING
    monkeypatch.setattr(ImagingService, "_verify_and_publish", original_verify)
    checkpoint = next(temp_storage.rglob("image.partial.checkpoint.json"))
    original_payload = checkpoint.read_bytes()
    checkpoint.unlink()
    with pytest.raises(ImagingDestinationError):
        service.acquire(interrupted.id, str(source))
    checkpoint.write_text(json.dumps({**json.loads(original_payload), "bad_regions": []}), encoding="utf-8")
    with pytest.raises(ImagingDestinationError):
        service.acquire(interrupted.id, str(source))
    checkpoint.write_bytes(original_payload)
    completed = service.acquire(interrupted.id, str(source))

    payload = json.loads(_manifest_path(temp_storage, completed).read_text(encoding="utf-8"))
    assert completed.state is ImagingState.BYTE_VERIFIED
    assert len(payload["bad_regions"]) == 1


def test_cancel_before_first_byte_can_restart_or_abandon(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    service = ImagingService(manager)
    number = _case(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    operation = service.reserve(number)
    with pytest.raises(ImagingInterruptedError):
        service.acquire(operation.id, str(source), cancelled=lambda: True)
    other = service.reserve(number)
    from trace_core.cases.service import InvalidCaseStateError

    with pytest.raises(InvalidCaseStateError):
        service.acquire(operation.id, str(source))
    service.abandon(other.id)
    completed = service.acquire(operation.id, str(source))
    assert _image_path(temp_storage, completed).read_bytes() == source.read_bytes()
    interrupted = service.reserve(number)
    with pytest.raises(ImagingInterruptedError):
        service.acquire(interrupted.id, str(source), cancelled=lambda: True)
    assert service.abandon(interrupted.id).state is ImagingState.FAILED


def test_resume_preserves_uncommitted_tail(tmp_path: Path, temp_storage: Path) -> None:
    service = ImagingService(manager := _manager(tmp_path))
    operation = service.reserve(_case(manager))
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2 * 1024 * 1024)
    positions: list[int] = []
    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            operation.id,
            str(source),
            progress=lambda done, _: positions.append(done),
            cancelled=lambda: bool(positions),
        )
    partial = next(temp_storage.rglob("image.partial"))
    with partial.open("ab") as handle:
        handle.write(b"uncommitted")
    completed = service.acquire(operation.id, str(source))
    assert _image_path(temp_storage, completed).read_bytes() == source.read_bytes()
    assert next(partial.parent.glob("uncommitted-*")).read_bytes() == b"uncommitted"


def test_manifest_identity_and_actual_readback(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    completed = service.acquire(service.reserve(_case(manager)).id, str(source))
    manifest = _manifest_path(temp_storage, completed)
    data = json.loads(manifest.read_bytes())
    for field, value in (
        ("operation_id", str(completed.case_id)),
        ("case_number", "wrong"),
        ("piecewise", {**data["piecewise"], "count": 2}),
        ("source", {**data["source"], "protection": "WRITABLE"}),
    ):
        manifest.write_text(json.dumps({**data, field: value}), encoding="utf-8")
        assert not service.verify_image(completed.id)
    manifest.write_text(json.dumps(data), encoding="utf-8")
    image = _image_path(temp_storage, completed)
    image.write_bytes(b"short")
    assert not service.verify_image(completed.id)
    event = AuditService(manager).list_events(AuditFilterDto(action=AuditAction.IMAGING_VERIFYING))[0]
    details = json.loads(event.payload_json)["details"]
    assert details["readback_sha256"] == hashlib.sha256(b"short").hexdigest()
    assert details["readback_bytes"] == 5
    assert details["complete"] is False


@pytest.mark.usefixtures("separate_disks")
def test_source_replaced_after_gate_is_refused(tmp_path: Path, temp_storage: Path) -> None:
    from trace_core.imaging.domain import ImagingSourceChangedError

    manager = _manager(tmp_path)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)

    class Swap(FakeDeviceService):
        def check_device(self, node: str, *, inspection, allow_real_hardware: bool = False) -> GateCheck:
            gate = super().check_device(node, inspection=inspection, allow_real_hardware=allow_real_hardware)
            source.rename(tmp_path / "original.dd")
            source.write_bytes(bytes(4096))
            return gate

    service = ImagingService(manager, device_service=cast(DeviceService, Swap(str(source), 4096)))
    with pytest.raises(ImagingSourceChangedError):
        service.acquire(service.reserve(_case(manager)).id, str(source), allow_real_hardware=True)
    assert not list(temp_storage.rglob("image.raw"))


def test_published_link_recovers_and_cleanup_failure_keeps_success(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.imaging import acquisition

    manager = _manager(tmp_path)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    service = ImagingService(manager)
    operation = service.reserve(_case(manager))
    publish = acquisition.publish_image

    def stop(partial: Path, image: Path, **kwargs: object) -> None:
        image.hardlink_to(partial)
        raise RuntimeError("stopped")

    def fail_cleanup(checkpoint: Path) -> None:
        raise OSError("busy")

    monkeypatch.setattr(acquisition, "publish_image", stop)
    with pytest.raises(RuntimeError, match="stopped"):
        service.acquire(operation.id, str(source))
    monkeypatch.setattr(acquisition, "publish_image", publish)
    monkeypatch.setattr(acquisition, "discard_checkpoint", fail_cleanup)
    completed = service.acquire(operation.id, str(source))
    assert completed.state is ImagingState.BYTE_VERIFIED
    assert len(AuditService(manager).list_events(AuditFilterDto(action=AuditAction.IMAGING_COMPLETED))) == 1


def test_losing_unseal_preserves_existing_winner(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    service = ImagingService(manager)
    completed = service.acquire(service.reserve(_case(manager)).id, str(source))
    service.seal_image(completed.id, "correct-passphrase")
    out = tmp_path / "unsealed.raw"

    def lose(sealed: Path, target: Path, passphrase: str, operation_digest: str) -> str:
        target.write_bytes(b"winner")
        raise ValidationError("collision")

    monkeypatch.setattr("trace_core.imaging.sealing.open_sealed", lose)
    with pytest.raises(ValidationError, match="collision"):
        service.open_sealed_image(completed.id, "correct-passphrase", out)
    assert out.read_bytes() == b"winner"


def test_resume_checks_damage_journal_and_keeps_recovered_ranges(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.imaging import acquisition

    manager = _manager(tmp_path)
    service = ImagingService(manager)
    operation = service.reserve(_case(manager))
    unit = 1024 * 1024
    source = synthetic.write_disk(tmp_path / "disk.dd", size=3 * unit)
    original = FileSource.read

    def damaged(self: FileSource, size: int) -> bytes:
        assert self._handle is not None
        position = self._handle.tell()
        if any(position <= bad < position + size for bad in (512, unit + 512)):
            raise ImagingMediaError("damaged sector")
        return original(self, size)

    monkeypatch.setattr(FileSource, "read", damaged)
    monkeypatch.setattr(acquisition, "_CHECKPOINT_BYTES", unit - 1)
    positions: list[int] = []
    with pytest.raises(ImagingInterruptedError):
        service.acquire(
            operation.id,
            str(source),
            progress=lambda done, _: positions.append(done),
            cancelled=lambda: len(positions) == 2,
        )
    journal = next(temp_storage.rglob("*.regions"))
    saved = journal.read_bytes()
    assert len(saved.splitlines()) == 2
    journal.write_bytes(saved.replace(b"damaged", b"changed"))
    with pytest.raises(ImagingDestinationError):
        service.acquire(operation.id, str(source))
    journal.write_bytes(saved)
    completed = service.acquire(operation.id, str(source))
    assert service.verify_image(completed.id)
    manifest = json.loads(_manifest_path(temp_storage, completed).read_bytes())
    assert [region["offset"] for region in manifest["bad_regions"]] == [512, unit + 512]
    assert not journal.exists()


def test_seal_metadata_is_available_to_the_dossier(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    completed = service.acquire(service.reserve(_case(manager)).id, str(source))

    assert service.seal_metadata(completed.id) is None
    encryption = service.seal_image(completed.id, "correct-passphrase")
    metadata = service.seal_metadata(completed.id)
    assert metadata is not None
    assert metadata["sealed_relpath"] == encryption.sealed_relpath


def test_dossier_inspection_keeps_the_count_but_not_piece_hashes(tmp_path: Path, temp_storage: Path) -> None:
    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=2048)
    completed = service.acquire(service.reserve(_case(manager)).id, str(source))

    compact = service.inspect(completed.id)
    piece = compact.manifest["piecewise"]
    assert isinstance(piece, dict)
    assert piece["hashes"] == ()
    assert piece["hash_count"] == piece["count"] > 0
    full = service.inspect(completed.id, include_hashes=True)
    full_piece = full.manifest["piecewise"]
    assert isinstance(full_piece, dict)
    assert len(full_piece["hashes"]) == piece["count"]


def test_a_crashed_fallback_publication_is_recovered(
    tmp_path: Path, temp_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from trace_core.imaging import acquisition, destination
    from trace_core.imaging.paths import operation_paths

    manager = _manager(tmp_path)
    service = ImagingService(manager)
    source = synthetic.write_disk(tmp_path / "disk.dd", size=4096)
    operation = service.reserve(_case(manager))
    partial = operation_paths(operation.case_number, operation.id).partial
    import errno

    real_link = os.link
    real_publish = acquisition.publish_image

    def no_links(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError(errno.ENOTSUP, "hard links unavailable")

    def crash_before_seal(path: Path, target: Path, **kwargs: object) -> None:
        real_publish(path, target)
        assert path == partial
        assert path.exists()
        assert target.exists()
        assert not path.samefile(target)
        raise RuntimeError("crash after copy")

    monkeypatch.setattr(destination.os, "link", no_links)
    monkeypatch.setattr(acquisition, "publish_image", crash_before_seal)
    with pytest.raises(RuntimeError, match="crash after copy"):
        service.acquire(operation.id, str(source))

    monkeypatch.setattr(destination.os, "link", real_link)
    monkeypatch.setattr(acquisition, "publish_image", real_publish)
    calls: list[int] = []
    real_verify = acquisition.verify_image_with_pieces

    def counting(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(1)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(acquisition, "verify_image_with_pieces", counting)
    completed = service.acquire(operation.id, str(source))
    assert completed.state is ImagingState.BYTE_VERIFIED
    assert len(calls) == 1
    journal = destination.publication_journal(operation_paths(completed.case_number, completed.id).image)
    assert not journal.exists()


def test_a_matching_image_without_a_publication_record_is_kept_for_review(tmp_path: Path) -> None:
    from trace_core.imaging.acquisition import AcquisitionWorkflow
    from trace_core.imaging.domain import ImagingPublishError

    data = b"trace" * 1024
    partial, image = tmp_path / "image.partial", tmp_path / "image.raw"
    partial.write_bytes(data)
    image.write_bytes(data)

    with pytest.raises(ImagingPublishError, match="unowned"):
        AcquisitionWorkflow._publish_completed(partial, image, len(data), hashlib.sha256(data).hexdigest())
    assert partial.exists()
    assert image.exists()
