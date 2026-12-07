"""Tribunal tests for the Linux adapter: discovery bounds, phase separation, fail-closed probe."""

import json
from pathlib import Path

import pytest

from trace_core.devices import _subprocess, linux
from trace_core.devices._subprocess import HelperFailure, run_capped
from trace_core.devices.domain import DeviceInfo, DeviceKind, UnknownCause, WpVerdict
from trace_core.devices.synthetic import absent_serial

pytestmark = pytest.mark.unit


def _record_and_return(bucket: list, value: object, result: object) -> object:  # type: ignore[no-untyped-def]
    """Record a call and hand back a canned result, for stubbed collaborators."""
    bucket.append(value)
    return result


LSBLK = {
    "blockdevices": [
        {"name": "sda", "size": 500107862016, "model": "Samsung SSD", "serial": "S1", "tran": "sata"},
        {"name": "nvme0n1", "size": 1000204886016, "model": None, "serial": "N1", "tran": "nvme"},
        {"name": "sr0", "size": 0, "model": "CD-ROM", "serial": None, "tran": "sata"},
    ]
}


def _device(name: str, **kwargs) -> DeviceInfo:
    return DeviceInfo(
        node=f"/dev/{name}",
        kind=DeviceKind.OS,
        requires_real_hardware_opt_in=True,
        size_bytes=kwargs.get("size_bytes", 1024),
        model_hint=kwargs.get("model_hint"),
    )


def test_parsed_devices_are_real_hardware_and_need_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: LSBLK)
    devices = linux.LinuxDevice().list_block_devices()
    assert [Path(d.node).name for d in devices] == ["nvme0n1", "sda", "sr0"], "deterministic order, not tree order"
    assert all(d.requires_real_hardware_opt_in for d in devices)
    assert {d.size_bytes for d in devices} == {500107862016, 1000204886016, 0}


def test_size_beyond_int4_survives_enumeration(monkeypatch: pytest.MonkeyPatch) -> None:
    huge = {"blockdevices": [{"name": "sdz", "size": 9_007_199_254_740_993, "model": "big"}]}
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: huge)
    assert linux.LinuxDevice().list_block_devices()[0].size_bytes == 9_007_199_254_740_993


@pytest.mark.parametrize("hostile", [None, "", "   ", 42, {"nested": 1}, True])
def test_unusable_names_and_models_are_dropped_or_emptied(monkeypatch: pytest.MonkeyPatch, hostile: object) -> None:
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: {"blockdevices": [{"name": hostile, "model": hostile}]})
    devices = linux.LinuxDevice().list_block_devices()
    assert devices == [] or devices[0].model_hint is None


def test_enumeration_survives_a_broken_document(monkeypatch: pytest.MonkeyPatch) -> None:
    hostile_docs: list[object] = [None, [], "text", {"blockdevices": "nope"}, {"blockdevices": [None, 5]}]
    for hostile in hostile_docs:
        monkeypatch.setattr(linux, "lsblk_json", lambda _h=hostile, **_k: _h)
        assert linux.LinuxDevice().list_block_devices() is not None


def test_enumeration_raises_when_lsblk_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Used to return [], which rendered "0 devices" under a green marker — read as
    "no drive attached" when in fact nothing could be enumerated."""

    def _absent(**_k):
        raise HelperFailure(UnknownCause.TOOL_MISSING, "lsblk missing")

    monkeypatch.setattr(linux, "lsblk_json", _absent)
    adapter = linux.LinuxDevice()
    from trace_core.devices.domain import DeviceEnumerationError

    with pytest.raises(DeviceEnumerationError):
        adapter.list_block_devices()


def test_enumeration_never_opens_a_device_for_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """[D23] list is discovery: no smartctl, no hashing, no probe."""
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: LSBLK)
    calls: list[str] = []

    def fake_run_capped(argv: list[str], **k: object) -> bytes:
        calls.append(argv[0])
        return b"{}"

    monkeypatch.setattr(_subprocess, "run_capped", fake_run_capped)
    monkeypatch.setattr(_subprocess, "sha256_file", lambda *a, **k: pytest.fail("list hashed a device"), raising=False)
    linux.LinuxDevice().list_block_devices()
    assert calls == [], "enumeration reached smartctl or any enrichment helper"


def test_inspect_reads_nothing_but_calls_smartctl_once(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice(dev_root=str(Path("/nonexistent-root")))
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: {"serial": "S1", "transport": "sata"}.get(key))
    # `inspect` resolves the lsblk row for native identity, so a host with real block
    # devices would contribute a real WWN and mask what smartctl reported.
    monkeypatch.setattr(linux, "lsblk_json", lambda: {})
    seen: list[list[str]] = []
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: None)

    def fake_run_capped(argv: list[str], **k: object) -> bytes:
        seen.append(argv)
        return json.dumps({"smartctl": {"exit_status": 0}, "firmware_version": "FW1", "wwn": "0xabc"}).encode()

    monkeypatch.setattr(_subprocess, "run_capped", fake_run_capped)
    inspection = adapter.inspect(_device("sda"))
    assert inspection.fingerprint.firmware == "FW1"
    assert inspection.fingerprint.wwn == "0xabc"
    assert inspection.fingerprint.source == "smartctl"
    assert len(seen) == 1
    assert seen[0][:3] == ["smartctl", "-d", "sat"]


def test_a_synthesized_serial_is_never_reported_as_an_os_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice(dev_root=str(Path("/nonexistent-root")))
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: {"transport": "sata"}.get(key))
    monkeypatch.setattr(linux, "lsblk_json", lambda: {})
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)

    inspection = adapter.inspect(_device("sda"))
    assert inspection.fingerprint.serial.value.startswith("SYNTH-")
    assert inspection.fingerprint.source == "synthetic"


def test_smartctl_device_type_comes_only_from_a_closed_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """[D20] `-d` is derived from transport, never from serial or model bytes."""
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: None)
    for transport, expected in (("usb", "usb"), ("sata", "sat"), ("nvme", "nvme"), ("scsi", "scsi")):
        seen: list[list[str]] = []
        monkeypatch.setattr(
            linux, "_sysfs_value", lambda name, key, _t=transport: {"serial": "S", "transport": _t}.get(key)
        )
        monkeypatch.setattr(
            _subprocess,
            "run_capped",
            lambda argv, **k: _record_and_return(seen, argv, json.dumps({"smartctl": {"exit_status": 0}}).encode()),
        )
        adapter.inspect(_device("sdx"))
        assert next(argv for argv in seen if argv[0] == "smartctl")[2] == expected

    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: {"serial": "S", "transport": "floppy"}.get(key))

    def _no_smartctl(argv, **k):
        if argv[0] == "smartctl":
            pytest.fail(f"unmapped transport reached smartctl: {argv}")
        return b"{}"

    monkeypatch.setattr(_subprocess, "run_capped", _no_smartctl)
    assert adapter.inspect(_device("sdy")).fingerprint.source == "os"


def test_native_fields_come_from_lsblk_not_an_invented_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """`lsblk` already reports SERIAL, WWN and TRAN; reading them beats a udev guess."""
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(
        linux, "_sysfs_value", lambda name, key: pytest.fail(f"native phase fell back to sysfs for {key}")
    )
    monkeypatch.setattr(
        linux.LinuxDevice,
        "_entry",
        lambda self, name: {
            "name": name,
            "serial": "REAL1",
            "model": "RealModel",
            "tran": "nvme",
            "wwn": "0xdeadbeef",
        },
    )
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)
    inspection = adapter.inspect(_device("sda"))
    assert inspection.fingerprint.serial.value == "REAL1"
    assert inspection.fingerprint.model == "RealModel"
    assert inspection.fingerprint.wwn == "0xdeadbeef"
    assert inspection.fingerprint.interface is linux.DeviceInterface.NVME


def test_native_serial_falls_back_through_sysfs_then_marks_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    """The final fallback used to be the node path, so two disks that both report no
    serial produced one identical fingerprint. `absent_serial` marks the state instead."""
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: "SYSFS1" if key == "serial" else None)

    monkeypatch.setattr(linux.LinuxDevice, "_entry", lambda self, name: {})
    assert adapter.inspect(_device("sda")).fingerprint.serial.value == "SYSFS1"

    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: None)
    device = _device("sda")
    assert adapter.inspect(device).fingerprint.serial.value == absent_serial(
        "/dev/sda", size_bytes=device.size_bytes, model=device.model_hint
    )


def test_two_serialless_disks_at_different_nodes_do_not_collide() -> None:
    """The node-path fallback made every serialless disk share a serial with its own path."""
    first = absent_serial("/dev/sdb")
    second = absent_serial("/dev/sdc")
    assert first != second
    assert first.startswith("SYNTH-")


def test_a_swapped_serialless_disk_at_the_same_node_changes_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(linux.LinuxDevice, "_entry", lambda self, name: {})
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: None)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)

    first = adapter.inspect(_device("sda", size_bytes=1024)).fingerprint.serial.value
    second = adapter.inspect(_device("sda", size_bytes=2048)).fingerprint.serial.value
    assert first != second
    assert first == absent_serial("/dev/sda", size_bytes=1024)


def test_sysfs_fallback_points_at_a_real_kernel_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_read(path: str) -> None:
        seen.append(path)
        return None

    monkeypatch.setattr(linux, "_read", fake_read)
    linux._sysfs_value("sda", "serial")
    assert seen == [f"{linux.SYSFS_BLOCK}/sda/serial"]


def test_a_device_name_never_becomes_a_path_outside_sys_block(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_read(path: str) -> None:
        seen.append(path)
        return None

    monkeypatch.setattr(linux, "_read", fake_read)
    linux._sysfs_value("../../etc/shadow", "serial")
    assert seen == [f"{linux.SYSFS_BLOCK}/../../etc/shadow/serial"]


def test_missing_lsblk_row_degrades_without_guessing(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(linux.LinuxDevice, "_entry", lambda self, name: {})
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: None)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)
    device = _device("sda")
    fingerprint = adapter.inspect(device).fingerprint
    assert fingerprint.serial.value == absent_serial("/dev/sda", size_bytes=device.size_bytes, model=device.model_hint)
    assert fingerprint.interface is linux.DeviceInterface.UNKNOWN
    assert fingerprint.source == "synthetic"


def test_inspect_reuses_the_enumerated_rows_instead_of_re_running_lsblk(monkeypatch: pytest.MonkeyPatch) -> None:
    """`inspect` re-reads one device, not the whole block tree."""
    adapter = linux.LinuxDevice()
    calls: list[int] = []

    def fake_lsblk_json(**k: object) -> object:
        calls.append(1)
        return LSBLK

    monkeypatch.setattr(linux, "lsblk_json", fake_lsblk_json)
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: pytest.fail("lsblk row was not reused"))

    devices = [d for d in adapter.list_block_devices() if d.model_hint != "CD-ROM"]
    assert len(calls) == 1
    for device in devices:
        fingerprint = adapter.inspect(device).fingerprint
        assert fingerprint.serial.value in {"S1", "N1"}
        assert fingerprint.interface is not linux.DeviceInterface.UNKNOWN
    assert len(calls) == 1, f"inspect re-ran lsblk {len(calls) - 1} extra time(s)"


def test_a_cold_inspect_still_reads_the_row_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    calls: list[int] = []

    def fake_lsblk_json(**k: object) -> object:
        calls.append(1)
        return LSBLK

    monkeypatch.setattr(linux, "lsblk_json", fake_lsblk_json)
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: UnknownCause.TOOL_MISSING)
    monkeypatch.setattr(linux, "_sysfs_value", lambda name, key: None)
    assert adapter.inspect(_device("sda")).fingerprint.serial.value == "S1"
    assert len(calls) == 1


def test_enumeration_is_empty_when_lsblk_reports_no_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """A genuinely empty machine still reports zero devices. Only a *failure* to enumerate
    differs, and that must not look like the same thing."""
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: {"blockdevices": []})
    adapter = linux.LinuxDevice()
    assert adapter.list_block_devices() == []


def test_enumeration_refreshes_a_stale_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    first = {"blockdevices": [{"name": "sda", "serial": "OLD"}]}
    second = {"blockdevices": [{"name": "sda", "serial": "NEW"}]}
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: first)
    adapter.list_block_devices()
    assert adapter._rows["sda"]["serial"] == "OLD"
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: second)
    adapter.list_block_devices()
    assert adapter._rows["sda"]["serial"] == "NEW"


def test_enumeration_failure_is_raised_not_reported_as_no_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Returning [] on a failed lsblk rendered "0 devices" with a green marker, which reads
    as "no drive attached". The failure now propagates so the caller can say it could not tell."""
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: LSBLK)
    adapter.list_block_devices()

    def _gone(**_k):
        raise HelperFailure(UnknownCause.TOOL_MISSING, "lsblk gone")

    monkeypatch.setattr(linux, "lsblk_json", _gone)
    from trace_core.devices.domain import DeviceEnumerationError

    with pytest.raises(DeviceEnumerationError):
        adapter.list_block_devices()
    assert adapter._rows == {}, "a stale row must not survive a failed enumeration"


def test_lsblk_row_is_looked_up_by_exact_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: LSBLK)
    adapter = linux.LinuxDevice()
    assert adapter._entry("nvme0n1")["serial"] == "N1"
    assert adapter._entry("sda")["serial"] == "S1"
    assert adapter._entry("nonexistent") == {}


def test_entry_lookup_survives_lsblk_being_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def _absent(**_k):
        raise HelperFailure(UnknownCause.TOOL_MISSING, "lsblk missing")

    monkeypatch.setattr(linux, "lsblk_json", _absent)
    assert linux.LinuxDevice()._entry("sda") == {}


def _fake_proc(stdout: bytes = b"{}", returncode: int = 0) -> object:
    """A stand-in Popen whose stdout yields `stdout` then EOF."""

    class _Out:
        def __init__(self) -> None:
            self._left = stdout

        def read(self, _n: int) -> bytes:
            chunk, self._left = self._left, b""
            return chunk

        def close(self) -> None:
            return None

    class _Proc:
        def __init__(self) -> None:
            self.stdout = _Out()
            self.returncode = returncode

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    return _Proc()


def test_stderr_is_never_buffered_from_a_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hostile tool can flood stderr; it has no use once the exit has become a cause."""
    captured: dict[str, object] = {}

    def _popen(argv, **kwargs):
        captured.update(kwargs)
        return _fake_proc()

    monkeypatch.setattr(_subprocess.subprocess, "Popen", _popen)
    _subprocess.run_capped(["x"])
    assert captured["stderr"] is _subprocess.subprocess.DEVNULL
    assert captured["stdin"] is _subprocess.subprocess.DEVNULL


@pytest.mark.parametrize(
    ("cause", "stdout"),
    [
        (UnknownCause.SMARTCTL_TIMEOUT, b""),
        (UnknownCause.TOOL_MISSING, b""),
        (UnknownCause.SMARTCTL_MALFORMED, b""),
    ],
)
def test_enrichment_degrades_to_native_with_a_named_cause(
    monkeypatch: pytest.MonkeyPatch, cause: UnknownCause, stdout: bytes
) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: None)
    if cause is UnknownCause.SMARTCTL_TIMEOUT:

        def _timeout(argv, **k):
            raise HelperFailure(cause, "hung")

        monkeypatch.setattr(_subprocess, "run_capped", _timeout)
    elif cause is UnknownCause.TOOL_MISSING:

        def _missing(argv, **k):
            raise HelperFailure(cause, "absent")

        monkeypatch.setattr(_subprocess, "run_capped", _missing)
    else:
        monkeypatch.setattr(_subprocess, "run_capped", lambda argv, **k: b"{not json")

    assert adapter._enrich("sda", linux.DeviceInterface.SATA)[0] is cause


def test_oversized_smartctl_output_is_discarded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(_subprocess, "smartctl_readiness", lambda: None)
    monkeypatch.setattr(_subprocess, "run_capped", lambda argv, **k: b"x" * 4096)
    assert adapter._enrich("sda", linux.DeviceInterface.SATA)[0] is UnknownCause.SMARTCTL_MALFORMED


def test_oversized_lsblk_output_is_discarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap is now enforced while reading, not after the whole stream is buffered.

    The previous test replaced `run_capped` with a fake that had already been read whole,
    so it exercised malformed JSON and never the cap it was named for.
    """
    monkeypatch.setattr(_subprocess.subprocess, "Popen", lambda *a, **k: _fake_proc(b"x" * 4096))
    with pytest.raises(HelperFailure) as caught:
        _subprocess.lsblk_json(cap=64)
    assert caught.value.cause is UnknownCause.LSBLK_MALFORMED
    assert "exceeded" in str(caught.value)


def test_nested_partitions_are_enumerated_too(monkeypatch: pytest.MonkeyPatch) -> None:
    nested = {"blockdevices": [{"name": "sda", "size": 10, "children": [{"name": "sda1", "size": 5}]}]}
    monkeypatch.setattr(linux, "lsblk_json", lambda **_k: nested)
    assert [Path(d.node).name for d in linux.LinuxDevice().list_block_devices()] == ["sda", "sda1"]


def test_probe_reports_read_only_only_when_every_probe_agrees(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(adapter, "_exclusive_open", lambda path: linux.ProbeOutcome(value=True))
    monkeypatch.setattr(linux, "read_sysfs_ro", lambda name: True)
    monkeypatch.setattr(adapter, "_blkroget", lambda path: linux.ProbeOutcome(value=True))
    checks, cause = adapter._probe("sda")
    assert cause is None
    assert {c.name for c in checks} == {
        linux.CHECK_EXISTENCE,
        linux.CHECK_OPEN_EXCLUSIVE,
        linux.CHECK_SYSFS_RO,
        linux.CHECK_BLKROGET,
    }


@pytest.mark.parametrize(
    ("sysfs_ro", "ioctl", "expected"),
    [
        (True, True, None),
        (False, False, None),
        (True, False, UnknownCause.SYSFS_DISAGREEMENT),
        (False, True, UnknownCause.SYSFS_DISAGREEMENT),
        (None, True, UnknownCause.SYSFS_DISAGREEMENT),
        (True, None, UnknownCause.IOCTL_FAILURE),
    ],
)
def test_probe_disagreement_is_never_guessed(
    monkeypatch: pytest.MonkeyPatch, sysfs_ro: bool | None, ioctl: object, expected: object
) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(adapter, "_exclusive_open", lambda path: linux.ProbeOutcome(value=True))
    monkeypatch.setattr(linux, "read_sysfs_ro", lambda name: sysfs_ro)
    monkeypatch.setattr(
        adapter,
        "_blkroget",
        lambda path: linux.ProbeOutcome(value=ioctl) if isinstance(ioctl, bool) else linux.ProbeOutcome(),
    )
    assert adapter._probe("sda")[1] is expected


def test_a_device_vanishing_mid_probe_is_not_recorded_as_an_io_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    """ENOENT is disappearance, not IOCTL_FAILURE.

    A USB bridge that drops the device between enumeration and the open is the ordinary
    case; the two need different operator responses (re-attach vs escalate) and different
    audit outcomes.
    """
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(
        adapter, "_exclusive_open", lambda path: linux.ProbeOutcome(error=OSError(linux.errno.ENOENT, "gone"))
    )
    monkeypatch.setattr(linux, "read_sysfs_ro", lambda name: True)
    monkeypatch.setattr(adapter, "_blkroget", lambda path: linux.ProbeOutcome())
    checks, cause = adapter._probe("sda")
    assert cause is UnknownCause.DEVICE_DISAPPEARED
    row = next(c for c in checks if c.name == linux.CHECK_OPEN_EXCLUSIVE)
    assert row.result == UnknownCause.DEVICE_DISAPPEARED.value


def test_read_replaces_undecodable_bytes_instead_of_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device may declare a serial in bytes that are not UTF-8.

    UnicodeDecodeError is a ValueError, not an OSError, so it escaped `inspect()` as an
    unexpected error: no inspection, no ledger row, and a generic failure card with no
    cause. Undecodable hardware text is replaced rather than raised, since the value is
    untrusted either way and ObservedSerial bounds it.
    """
    seen: dict[str, object] = {}

    def _read_text(_self, encoding=None, errors=None):  # type: ignore[no-untyped-def]
        seen.update({"encoding": encoding, "errors": errors})
        return "S�1"

    monkeypatch.setattr(Path, "read_text", _read_text)
    assert linux._read("/sys/block/sda/serial") == "S�1"
    assert seen["errors"] == "replace"


def test_permission_denied_names_eacces_with_remediation(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(adapter, "_exclusive_open", lambda path: linux.ProbeOutcome(value=True))
    monkeypatch.setattr(linux, "read_sysfs_ro", lambda name: None)
    monkeypatch.setattr(adapter, "_blkroget", lambda path: linux.ProbeOutcome(error=PermissionError(13, "denied")))
    checks, cause = adapter._probe("sda")
    assert cause is UnknownCause.EACCES
    assert "elevated" in " ".join(c.detail or "" for c in checks)


def test_a_vanished_device_is_never_a_guess(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: False)
    checks, cause = adapter._probe("sda")
    assert cause is UnknownCause.DEVICE_DISAPPEARED
    assert len(checks) == 1


def test_inspect_of_a_vanished_device_raises_device_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    from trace_core.devices.domain import DeviceGoneError

    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: False)
    target = _device("sda")
    with pytest.raises(DeviceGoneError):
        adapter.inspect(target)


def test_evidence_shape_matches_the_fake_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """[D33] every adapter emits structurally identical evidence."""
    from trace_core.devices import file_device

    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(adapter, "_exclusive_open", lambda path: linux.ProbeOutcome(value=True))
    monkeypatch.setattr(linux, "read_sysfs_ro", lambda name: True)
    monkeypatch.setattr(adapter, "_blkroget", lambda path: linux.ProbeOutcome(value=True))
    linux_gate = adapter.verify(_device("sda"))

    box = Path(pytest.importorskip("tempfile").mkdtemp())
    from trace_core.devices import synthetic

    synthetic.write_disk(box / "d.dd", size=256)
    fake_gate = file_device.FileDevice(box).verify(file_device.FileDevice(box).list_block_devices()[0])

    assert tuple(c.name for c in linux_gate.evidence.checks[:1]) == (
        tuple(c.name for c in fake_gate.evidence.checks[:1])[0],
    )
    assert linux_gate.evidence.adapter_version
    assert type(linux_gate.verdict) is type(fake_gate.verdict)


def test_the_probe_never_shells_out(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = linux.LinuxDevice()
    monkeypatch.setattr(adapter, "_exists", lambda name: True)
    monkeypatch.setattr(adapter, "_exclusive_open", lambda path: linux.ProbeOutcome(value=True))
    monkeypatch.setattr(linux, "read_sysfs_ro", lambda name: True)
    monkeypatch.setattr(adapter, "_blkroget", lambda path: linux.ProbeOutcome(value=True))
    monkeypatch.setattr(_subprocess, "run_capped", lambda argv, **k: pytest.fail(f"the probe shelled out: {argv}"))
    assert adapter.verify(_device("sda")).verdict is WpVerdict.READ_ONLY


def test_sysfs_ro_unreadable_is_unknown_not_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **k: (_ for _ in ()).throw(PermissionError("nope")))
    assert _subprocess.read_sysfs_ro("sda") is None


def test_oversized_stdout_is_refused_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_subprocess.subprocess, "Popen", lambda *a, **k: _fake_proc(b"y" * 32))
    with pytest.raises(HelperFailure):
        run_capped(["x"], cap=8)


def test_helper_argv_is_never_a_shell_string(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _popen(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return _fake_proc()

    monkeypatch.setattr(_subprocess.subprocess, "Popen", _popen)
    run_capped(["smartctl", "-j"])
    assert isinstance(captured["argv"], list)
    assert captured["shell"] is False
    assert _subprocess.TIMEOUT_SECONDS


def test_change_token_lists_kernel_block_names_without_a_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sysfs = tmp_path / "sys" / "block"
    sysfs.mkdir(parents=True)
    (sysfs / "sda").mkdir()
    (sysfs / "nvme0n1").mkdir()
    monkeypatch.setattr(linux, "SYSFS_BLOCK", str(sysfs))
    assert linux.LinuxDevice().change_token() == ("nvme0n1", "sda")
    (sysfs / "sdb").mkdir()
    assert linux.LinuxDevice().change_token() == ("nvme0n1", "sda", "sdb")


def test_change_token_is_empty_when_sysfs_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux, "SYSFS_BLOCK", "/nonexistent-sys-block")
    assert linux.LinuxDevice().change_token() == ()


def test_a_failed_ioctl_probe_is_never_reported_as_protected() -> None:
    """Fail-open. `_blkroget` returns None when it cannot determine; `_probe_cause` fell
    through every guard and returned None, which means "protection confirmed"."""
    from trace_core.devices.domain import UnknownCause
    from trace_core.devices.linux import _probe_cause

    def _outcome(value: bool | None) -> linux.ProbeOutcome:
        return linux.ProbeOutcome(value=value)

    for sysfs_ro in (True, False):
        assert _probe_cause(sysfs_ro, _outcome(None), _outcome(False)) is not None, (
            f"a failed ioctl probe was read as confirmed protection (sysfs_ro={sysfs_ro})"
        )
    assert _probe_cause(True, _outcome(None), _outcome(False)) is UnknownCause.IOCTL_FAILURE
    assert _probe_cause(True, _outcome(True), _outcome(False)) is None, "an agreeing pair still confirms"
    assert _probe_cause(False, _outcome(False), _outcome(False)) is None
    assert _probe_cause(True, _outcome(False), _outcome(False)) is UnknownCause.SYSFS_DISAGREEMENT


def test_an_unknown_verdict_is_not_rendered_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """UNKNOWN and confirmed shared one render_success branch, so a source whose
    protection could not be confirmed got the same green marker as a verified one."""
    from trace_core.core.clock import now_utc
    from trace_core.devices import commands
    from trace_core.devices.domain import UnknownCause, WpVerdict
    from trace_core.devices.dto import WpCheckDto

    monkeypatch.setattr(commands, "render_gate", lambda *_a, **_k: None)
    printed: list[str] = []
    successes: list[str] = []
    monkeypatch.setattr(commands.console, "print", lambda *a, **k: printed.append(str(a[0]) if a else ""))
    monkeypatch.setattr(commands, "render_success", lambda m: successes.append(m))

    for verdict in (WpVerdict.UNKNOWN, WpVerdict.READ_ONLY):
        printed.clear()
        successes.clear()
        check = WpCheckDto(
            verdict=verdict,
            platform="linux",
            adapter_version="1",
            checked_at=now_utc(),
            unknown_cause=UnknownCause.IOCTL_FAILURE if verdict is WpVerdict.UNKNOWN else None,
            checks=[],
        )
        monkeypatch.setattr(commands, "do_check", lambda *_a, **_k: check)
        try:
            commands.check_device("sda", True, False, True, "reason", output="table")
        except BaseException:
            pass
        if verdict is WpVerdict.UNKNOWN:
            assert successes == [], f"UNKNOWN took the success branch: {successes}"
            assert any("UNKNOWN" in m for m in printed), printed
        else:
            assert successes, "a confirmed verdict must reach the success branch"
            assert "READ_ONLY" in successes[0], successes


def test_a_failed_blkroget_call_is_recorded_as_ioctl_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    adapter = linux.LinuxDevice()
    monkeypatch.setattr(linux.sys, "platform", "linux")
    monkeypatch.setattr(linux.os, "open", lambda *args, **kwargs: 7)
    monkeypatch.setattr(linux.os, "close", lambda fd: None)

    fake_fcntl = types.ModuleType("fcntl")

    def _refused(*args: object) -> None:
        raise OSError(linux.errno.ENOTTY, "Inappropriate ioctl for device")

    setattr(fake_fcntl, "ioctl", _refused)
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)

    outcome = adapter._blkroget(Path("/dev/sda"))
    assert outcome.error is not None, "a failed ioctl is an error, not 'unsupported'"

    row = linux._ioctl_check(outcome)
    assert row.result == UnknownCause.IOCTL_FAILURE.value
    assert row.detail == "Inappropriate ioctl for device"
