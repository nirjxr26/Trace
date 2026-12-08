"""Lazy structured logging setup."""

from __future__ import annotations

import io
import sys
from typing import Any, TextIO, cast


class _CurrentStderr(io.TextIOBase):
    """Write to the current sys.stderr and never raise.

    structlog's PrintLoggerFactory captures the stream it is given. A runner or
    caller that replaces sys.stderr can leave that captured stream closed, and a
    log call then raised ValueError in the middle of an operation.
    """

    def write(self, text: str) -> int:
        try:
            return sys.stderr.write(text)
        except (OSError, ValueError):
            return 0

    def flush(self) -> None:
        try:
            sys.stderr.flush()
        except (OSError, ValueError):
            pass


_CONFIGURED = False


def configure_logging() -> None:
    global _CONFIGURED
    import structlog

    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=cast(TextIO, _CurrentStderr())))
    _CONFIGURED = True


def get_logger() -> Any:
    if not _CONFIGURED:
        configure_logging()
    import structlog

    return structlog.get_logger()


class _LazyLogger:
    def __getattr__(self, name: str) -> Any:
        return getattr(get_logger(), name)


logger = _LazyLogger()
