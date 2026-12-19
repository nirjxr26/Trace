import os
import stat
import sys
from pathlib import Path
from typing import Literal

from trace_core.core.clock import now_utc
from trace_core.core.database.session import sqlite_file_path
from trace_core.core.settings import settings
from trace_core.devices.domain import (
    CHECK_BOOT_DISK,
    BootDiskRefusalError,
    ProbeResult,
    ProtectionCheck,
    ProtectionEvidence,
)
from trace_core.imaging.domain import ImagingSourceUnavailableError

_UNKNOWN = "Cannot establish separate physical source, system and destination disks."


def _linux_disk(number: int) -> Path:
    if sys.platform != "linux":
        raise ImagingSourceUnavailableError(_UNKNOWN)
    entry = (Path("/sys/dev/block") / f"{os.major(number)}:{os.minor(number)}").resolve(strict=True)
    disk = entry.parent if (entry / "partition").is_file() else entry
    if "virtual" in disk.parts or any((disk / "slaves").iterdir()):
        raise ImagingSourceUnavailableError(_UNKNOWN)
    return disk


def _existing(path: Path) -> Path:
    path = path.absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return path.resolve(strict=True)


def require_separate_disks(node: str, database_url: str, destination: Path | None = None) -> None:
    from trace_core.devices import win32

    root = Path(settings.storage_root)
    outputs = [root, root / "keys", root / "cases", root / "locks", root / "update.lock"]
    if destination is not None:
        outputs.append(destination)
    database = sqlite_file_path(database_url)
    if database is not None:
        outputs.append(database)
    platform: Literal["linux", "windows"]
    try:
        if sys.platform == "win32":
            index = win32._index_of(node)
            systems = win32._system_volume_numbers()
            if index is None or not systems or None in systems.values():
                raise ImagingSourceUnavailableError(_UNKNOWN)
            boot = index in systems.values()
            overlap = not boot and any(win32.workspace_disk(str(_existing(path))) == index for path in outputs)
            platform = "windows"
            adapter = win32.ADAPTER_VERSION
        elif sys.platform == "linux":
            from trace_core.devices import linux

            info = os.stat(node, follow_symlinks=False)
            if not stat.S_ISBLK(info.st_mode):
                raise ImagingSourceUnavailableError(_UNKNOWN)
            source = _linux_disk(info.st_rdev)
            if source.name != Path(node).name or any((source / "holders").iterdir()):
                raise ImagingSourceUnavailableError("Select an independent whole physical disk.")
            for child in source.iterdir():
                if (child / "partition").is_file() and any((child / "holders").iterdir()):
                    raise ImagingSourceUnavailableError(_UNKNOWN)
            boot = any(
                source == _linux_disk(_existing(Path(path)).stat().st_dev)
                for path in ("/", "/boot", "/boot/efi", "/usr")
            )
            overlap = not boot and any(source == _linux_disk(_existing(path).stat().st_dev) for path in outputs)
            platform = "linux"
            adapter = linux.ADAPTER_VERSION
        else:
            raise ImagingSourceUnavailableError(_UNKNOWN)
    except (ValueError, OSError) as exc:
        raise ImagingSourceUnavailableError(_UNKNOWN) from exc
    if boot:
        raise BootDiskRefusalError(
            "The source hosts the running system.",
            ProtectionEvidence(
                platform=platform,
                checks=(ProtectionCheck(name=CHECK_BOOT_DISK, result=ProbeResult.TRUE),),
                adapter_version=adapter,
                checked_at=now_utc(),
            ),
        )
    if overlap:
        raise ImagingSourceUnavailableError("The source hosts Trace storage or its database.")
