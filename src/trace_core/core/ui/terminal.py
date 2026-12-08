import re
import sys
from contextlib import suppress
from typing import Any, Final

from rich.console import Console

from trace_core.core.logging import get_logger


def configure_utf8_streams() -> None:
    """Reconfigure stdout/stderr to UTF-8 where the runtime supports it."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except Exception:
                pass


configure_utf8_streams()


def _supports_char(char: str) -> bool:
    """Check if the active stdout encoding can render a unicode character."""
    try:
        char.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
        return True
    except (LookupError, UnicodeError):
        return False


def _icon(unicode: str, ascii_fallback: str) -> str:
    return unicode if _supports_char(unicode) else ascii_fallback


_ICONS: Final[dict[str, tuple[str, str]]] = {
    "rule": ("─", "-"),
    "error": ("✗", "[!]"),
    "arrow": ("→", "->"),
    "success": ("✓", "[OK]"),
    "warning": ("⚠", "[!]"),
}


def get_rule_char() -> str:
    """Return box drawing horizontal bar if supported, else fallback to ASCII dash."""
    return _icon(*_ICONS["rule"])


def get_error_icon() -> str:
    """Return UTF-8 cross mark if supported, else fallback to ASCII."""
    return _icon(*_ICONS["error"])


def get_arrow_char() -> str:
    """Return UTF-8 right arrow if supported, else fallback to ASCII."""
    return _icon(*_ICONS["arrow"])


def get_success_icon() -> str:
    """Return UTF-8 checkmark if supported, else fallback to ASCII."""
    return _icon(*_ICONS["success"])


def get_warning_icon() -> str:
    """Return UTF-8 warning symbol if supported, else fallback to ASCII."""
    return _icon(*_ICONS["warning"])


def _enable_windows_vt() -> None:
    """Enable VT processing on Windows cmd so ANSI passes through instead of ?[ leaks."""
    import os

    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception as exc:
        get_logger().debug("cannot enable Windows VT processing", error=str(exc))


_enable_windows_vt()

console = Console()


def clear_screen() -> None:
    """Clear terminal without leaking ANSI on legacy cmd. Single source for cls/clear."""
    import os

    fallback = "cls" if os.name == "nt" else "clear"
    if os.name == "nt" and not os.environ.get("WT_SESSION"):
        os.system(fallback)
        return
    try:
        console.clear()
    except Exception:
        with suppress(Exception):
            os.system(fallback)


_TERMINAL_ESCAPES_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI sequences
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC sequences
    r"|\x1b[@-Z\\-_]"  # other ESC sequences
    r"|[\x80-\x9f]"  # C1 controls
)


def sanitize_terminal(value: str) -> str:
    """Remove terminal escape sequences from untrusted text. Backstop for legacy rows."""
    text = _TERMINAL_ESCAPES_RE.sub("", value)
    return text.replace("\u2028", "\n").replace("\u2029", "\n")


def safe_text(value: Any) -> str:
    """Sanitize + escape user content for Rich markup contexts. Single source."""
    from rich.markup import escape

    return escape(sanitize_terminal(str(value)))
