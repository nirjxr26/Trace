import errno
import os
import stat
import sys
from pathlib import Path
from typing import BinaryIO, Protocol

from trace_core.imaging.domain import (
    ImagingMediaError,
    ImagingSource,
    ImagingSourceChangedError,
    ImagingSourceKind,
    ImagingSourceReadError,
    ImagingSourceUnavailableError,
)


class SourceReader(Protocol):
    def open(self, offset: int = 0) -> None: ...

    def read(self, size: int) -> bytes: ...

    def seek(self, offset: int) -> None: ...

    def verify_unchanged(self) -> None: ...

    def close(self) -> None: ...


class _SourceBase:
    kind = "source"

    def __init__(self) -> None:
        self._handle: BinaryIO | None = None

    def open(self, offset: int = 0) -> None:
        self._handle = self._open(offset)

    def _open(self, offset: int) -> BinaryIO:
        raise NotImplementedError

    def read(self, size: int) -> bytes:
        if self._handle is None:
            raise ImagingSourceReadError(f"The {self.kind} source is not open.")
        try:
            return self._handle.read(size)
        except OSError as exc:
            code = getattr(exc, "winerror", None)
            if (code is not None and code not in (23, 27)) or (code is None and exc.errno != errno.EIO):
                raise ImagingSourceUnavailableError("Source read failed outside the media recovery policy.") from exc
            raise ImagingMediaError(f"The {self.kind} source could not be read.") from exc

    def seek(self, offset: int) -> None:
        if self._handle is None:
            raise ImagingSourceReadError(f"The {self.kind} source is not open.")
        try:
            self._handle.seek(offset)
        except OSError as exc:
            raise ImagingSourceReadError(f"The {self.kind} source could not be positioned.") from exc

    def verify_unchanged(self) -> None:
        if not self._ready():
            raise ImagingSourceChangedError(f"The {self.kind} source handle is not open.")
        if not self._unchanged():
            raise ImagingSourceChangedError(f"The {self.kind} source changed while it was being read.")

    def _ready(self) -> bool:
        return self._handle is not None

    def _unchanged(self) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.close()
        except OSError as exc:
            raise ImagingSourceReadError(f"The {self.kind} source handle could not be closed.") from exc
        finally:
            self._handle = None
            self._reset()

    def _reset(self) -> None:
        return None


class FileSource(_SourceBase):
    kind = "fixture"

    def __init__(self, path: Path, expected_stat: os.stat_result) -> None:
        super().__init__()
        self.path = path
        self._expected = expected_stat

    def _open(self, offset: int) -> BinaryIO:
        if self.path.is_symlink():
            raise ImagingSourceUnavailableError("A symlinked fixture source is not accepted for acquisition.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError as exc:
            raise ImagingSourceUnavailableError("The fixture source is no longer present.") from exc
        except OSError as exc:
            raise ImagingSourceUnavailableError("The fixture source could not be opened read-only.") from exc
        try:
            opened = os.fstat(fd)
            if not self._same_object(opened):
                raise ImagingSourceChangedError("The fixture source changed before the read handle was bound.")
            if offset:
                os.lseek(fd, offset, os.SEEK_SET)
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def _unchanged(self) -> bool:
        handle = self._handle
        if handle is None:
            return False
        return self._same_object(os.fstat(handle.fileno()))

    def _same_object(self, current: os.stat_result) -> bool:
        return (
            current.st_dev == self._expected.st_dev
            and current.st_ino == self._expected.st_ino
            and current.st_size == self._expected.st_size
            and current.st_mtime_ns == self._expected.st_mtime_ns
        )


class BlockDeviceSource(_SourceBase):
    kind = "physical"

    def __init__(self, source: ImagingSource, expected_stat: os.stat_result | None) -> None:
        super().__init__()
        self.node = source.node
        self._expected = expected_stat
        self._source = source
        self.sector_size = 512
        self._identity: tuple[int, int] | None = None
        self._native: int | None = None

    def _open(self, offset: int) -> BinaryIO:
        fd: int | None = None
        try:
            native, fd = self._open_read_only()
            self._validate_handle(fd, native)
            identity = self._identity_of(fd)
            if offset:
                os.lseek(fd, offset, os.SEEK_SET)
            handle = os.fdopen(fd, "rb", buffering=0)
            fd = None
            self._identity = identity
            self._native = native
            return handle
        except (OSError, ValueError, ImagingSourceChangedError) as exc:
            if fd is not None:
                os.close(fd)
            if isinstance(exc, ImagingSourceChangedError):
                raise
            raise ImagingSourceUnavailableError("The physical source could not be opened read-only.") from exc

    def _ready(self) -> bool:
        return self._handle is not None and self._identity is not None

    def _unchanged(self) -> bool:
        handle = self._handle
        if handle is None:
            return False
        sector = self.sector_size
        try:
            self._validate_handle(handle.fileno(), self._native)
            return self.sector_size == sector and self._identity_of(handle.fileno()) == self._identity
        except (OSError, ValueError) as exc:
            raise ImagingSourceChangedError("The physical source identity could not be confirmed.") from exc

    def _reset(self) -> None:
        self._identity = None
        self._native = None

    def _open_read_only(self) -> tuple[int | None, int]:
        if os.name == "nt" and self.node.startswith("\\\\.\\"):
            import msvcrt

            from trace_core.devices.win32 import _close as close_win32
            from trace_core.devices.win32 import _try_open as try_win32

            handle, error = try_win32(self.node)
            if handle is None:
                raise ImagingSourceUnavailableError(
                    f"access denied for {self.node} (Win32 error {error}); re-run elevated"
                )
            try:
                fd = getattr(msvcrt, "open_osfhandle")(handle, os.O_RDONLY)
            except OSError:
                close_win32(handle)
                raise
            return handle, fd
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        return None, os.open(self.node, flags)

    def _validate_handle(self, fd: int, native: int | None) -> None:
        if native is not None:
            from trace_core.devices.win32 import _is_writable, handle_identity

            serial, size, sector = handle_identity(native)
            if self._source.protection == "READ_ONLY" and _is_writable(native) is not False:
                raise ImagingSourceChangedError("The source no longer reports read-only protection.")
        else:
            info = os.fstat(fd)
            if self._expected is None or not os.path.samestat(info, self._expected):
                raise ImagingSourceChangedError("The source changed before opening.")
            if stat.S_ISREG(info.st_mode):
                if info.st_size != self._source.size_bytes or info.st_mtime_ns != self._expected.st_mtime_ns:
                    raise ImagingSourceChangedError("The source file changed.")
                return
            if sys.platform != "linux" or not stat.S_ISBLK(info.st_mode):
                raise ImagingSourceChangedError("Cannot establish the physical device identity.")
            dev = Path("/sys/dev/block") / f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
            if self._source.protection == "READ_ONLY" and (dev / "ro").read_text().strip() != "1":
                raise ImagingSourceChangedError("The source no longer reports read-only protection.")
            serial_path = dev / "device/serial"
            if not serial_path.is_file():
                serial_path = dev / "serial"
            serial = serial_path.read_text(encoding="utf-8").strip()
            size = int((dev / "size").read_text()) * 512
            sector = int((dev / "queue/logical_block_size").read_text())
        if not serial or serial != self._source.serial or size != self._source.size_bytes:
            raise ImagingSourceChangedError("The open device does not match the inspection.")
        if sector not in (512, 1024, 2048, 4096) or size <= 0 or size % sector:
            raise ImagingSourceChangedError("The open device does not match the inspection.")
        self.sector_size = sector

    def _identity_of(self, fd: int) -> tuple[int, int]:
        file_stat = os.fstat(fd)
        return file_stat.st_dev, file_stat.st_ino


def open_source(source: ImagingSource, expected_stat: os.stat_result | None = None) -> SourceReader:
    if source.kind is ImagingSourceKind.OS:
        return BlockDeviceSource(source, expected_stat)
    if expected_stat is None:
        raise ImagingSourceUnavailableError("The fixture source has no recorded file identity.")
    return FileSource(Path(source.node), expected_stat)
