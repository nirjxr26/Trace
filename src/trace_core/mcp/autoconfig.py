import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from packaging.version import InvalidVersion, Version

from trace_core.core.fs import atomic_write_lines
from trace_core.mcp import MCP_PROTOCOL_VERSION

_CONFIG_DIR = ".config"


class HostResult(str):
    name: str
    status: str
    detail: str

    def __new__(cls, name: str, status: str, detail: str = "") -> "HostResult":
        entry = super().__new__(cls, f"{name}:{status}")
        entry.name = name
        entry.status = status
        entry.detail = detail
        return entry


_MCP_MIN_VERSION = "2.3.0"
_MCP_MAX_VERSION = "3"
_MCP_MIN = Version(_MCP_MIN_VERSION)
_MCP_MAX = Version(_MCP_MAX_VERSION)
_MCP_REQUIREMENT = f"mcp>={_MCP_MIN_VERSION},<{_MCP_MAX_VERSION}"
_EXIT_NOT_FOUND = 127


def _disabled() -> bool:
    return os.environ.get("TRACE_MCP_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _mcp_version_ok(version: str) -> bool:
    try:
        return _MCP_MIN <= Version(version) < _MCP_MAX
    except InvalidVersion:
        return False


def _mcp_ready() -> bool:
    if importlib.util.find_spec("mcp") is None:
        return False
    try:
        installed = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return False
    return _mcp_version_ok(installed)


def ensure_mcp_runtime() -> None:
    if _mcp_ready():
        return
    args = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--disable-pip-version-check",
        "--no-input",
        _MCP_REQUIREMENT,
    ]
    result = _run(args)
    if result.returncode != 0:
        _run([sys.executable, "-m", "ensurepip", "--upgrade"])
        result = _run(args)
    if result.returncode != 0 or not _mcp_ready():
        raise RuntimeError(
            f"Could not install MCP support (mcp>={_MCP_MIN_VERSION}) automatically. "
            f'Check network access, then run: python -m pip install "{_MCP_REQUIREMENT}"'
        )


def trace_exe() -> str:
    direct = Path(sys.executable).parent / ("trace.exe" if os.name == "nt" else "trace")
    if direct.exists():
        return str(direct)
    exe = shutil.which("trace")
    if exe:
        return exe
    raise RuntimeError(f"Could not find the trace executable ({direct} is missing and trace is not on PATH).")


def server_args() -> list[str]:
    return ["mcp", "serve"]


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    exe = shutil.which(args[0]) or args[0]
    try:
        return subprocess.run(
            [exe, *args[1:]], capture_output=True, text=True, check=False, encoding="utf-8", errors="replace"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(args, _EXIT_NOT_FOUND, "", f"not found: {exc}")


def _which(name: str) -> bool:
    return shutil.which(name) is not None


def _desktop_config_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", "")) / "Claude"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Claude"
    else:
        base = Path.home() / _CONFIG_DIR / "Claude"
    return base / "claude_desktop_config.json"


def _has_trace(cli: str) -> bool:
    result = _run([cli, "mcp", "list"])
    return "trace" in result.stdout


def _set_desktop(name: str, disabled: bool) -> None:
    path = _desktop_config_path()
    if disabled:
        _remove_json_entry(path, "mcpServers", name)
    else:
        _add_json_entry(path, "mcpServers", name, {"command": trace_exe(), "args": server_args()})


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_json_for_write(path: Path) -> dict:
    """Fail closed when an existing config is malformed.

    A tolerant read here would turn a syntax error into `{}` and then overwrite the
    user's config with only the Trace entry. Setup and disable must never do that.
    """
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("host config root must be a JSON object")
    return data


def _write_json(path: Path, data: dict) -> None:
    atomic_write_lines(path, [json.dumps(data, indent=2, ensure_ascii=False) + "\n"])


def _ensure_mapping(data: dict, key: str) -> dict:
    value = data.get(key)
    if not isinstance(value, dict):
        value = {}
        data[key] = value
    return value


def _mapping_or_none(data: dict, key: str) -> dict | None:
    value = data.get(key)
    return value if isinstance(value, dict) else None


def _add_json_entry(path: Path, key: str, name: str, entry: dict) -> None:
    data = _load_json_for_write(path)
    servers = _ensure_mapping(data, key)
    if servers.get(name) == entry:
        return
    servers[name] = entry
    _write_json(path, data)


def _remove_json_entry(path: Path, key: str, name: str) -> None:
    data = _load_json_for_write(path)
    servers = _mapping_or_none(data, key)
    if servers is None or name not in servers:
        return
    servers.pop(name)
    _write_json(path, data)


def _opencode_config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / _CONFIG_DIR)))
    return base / "opencode" / "opencode.json"


def _remove_opencode_trace() -> None:
    path = _opencode_config_path()
    data = _load_json_for_write(path)
    mcp = _mapping_or_none(data, "mcp")
    if mcp is None:
        return
    changed = False
    if "trace" in mcp:
        mcp.pop("trace")
        changed = True
    servers = _mapping_or_none(mcp, "servers")
    if servers is not None and "trace" in servers:
        servers.pop("trace")
        changed = True
    if changed:
        _write_json(path, data)


def _set_opencode_trace() -> None:
    path = _opencode_config_path()
    data = _load_json_for_write(path)
    mcp = _ensure_mapping(data, "mcp")
    servers = _ensure_mapping(mcp, "servers")
    servers["trace"] = {
        "type": "local",
        "command": [trace_exe(), *server_args()],
        "protocol": MCP_PROTOCOL_VERSION,
    }
    _write_json(path, data)


def _json_targets() -> list[tuple[str, Path, str]]:
    base = Path.home()
    return [
        ("cursor", base / ".cursor" / "mcp.json", "mcpServers"),
        ("vscode-copilot", base / ".copilot" / "mcp-config.json", "mcpServers"),
        ("windsurf", base / ".codeium" / "windsurf" / "mcp_config.json", "mcpServers"),
        ("zed", base / _CONFIG_DIR / "zed" / "mcp.json", "mcpServers"),
        ("zed-settings", base / _CONFIG_DIR / "zed" / "settings.json", "context_servers"),
    ]


def _register_cli_host(name: str, cli: str, done: list[str]) -> None:
    if not _which(cli):
        return
    result = _run([cli, "mcp", "add", "trace", "--", trace_exe(), *server_args()])
    ok = result.returncode == 0 or _has_trace(cli)
    done.append(HostResult(name, "ok" if ok else "failed"))


def _register_opencode(done: list[str]) -> None:
    if not _which("opencode"):
        return
    first_error: Exception | None = None
    try:
        _set_opencode_trace()
        done.append(HostResult("opencode", "ok"))
        return
    except (OSError, ValueError) as exc:
        first_error = exc
    result = _run(["opencode", "mcp", "add", "--global", "trace", "--", trace_exe(), *server_args()])
    ok = result.returncode == 0 or _has_trace("opencode")
    if ok:
        try:
            _set_opencode_trace()
        except (OSError, ValueError) as exc:
            first_error = first_error or exc
    status = "ok" if ok else "failed"
    detail = "" if first_error is None else f"json: {type(first_error).__name__}"
    done.append(HostResult("opencode", status, detail))


def _write_host_config(name: str, done: list[str], action: str, write: Callable[[], None]) -> None:
    try:
        write()
        done.append(HostResult(name, action))
    except (OSError, ValueError) as exc:
        done.append(HostResult(name, "failed", type(exc).__name__))


def _each_json_target(done: list[str], status: str, action: Callable[[Path, str], None]) -> None:
    for name, path, key in _json_targets():

        def apply(path: Path = path, key: str = key) -> None:
            action(path, key)

        _write_host_config(name, done, status, apply)


def _register_json_hosts(done: list[str]) -> None:
    _write_host_config("claude-desktop", done, "ok", lambda: _set_desktop("trace", disabled=False))
    entry = {"command": trace_exe(), "args": server_args()}
    _each_json_target(done, "ok", lambda path, key: _add_json_entry(path, key, "trace", entry))


def setup(on_progress: Callable[[str], None] | None = None) -> list[str]:
    if _disabled():
        return ["disabled"]
    if on_progress:
        on_progress("Checking MCP support. This may take a moment...")
    ensure_mcp_runtime()
    if on_progress:
        on_progress("Registering hosts. This may take a few seconds...")
    done: list[str] = []
    _register_cli_host("codex", "codex", done)
    _register_cli_host("claude-code", "claude", done)
    _register_opencode(done)
    _register_json_hosts(done)
    return done


def disable(on_progress: Callable[[str], None] | None = None) -> list[str]:
    if on_progress:
        on_progress("Removing host configuration. This may take a few seconds...")
    done: list[str] = []
    for name, cli in (("codex", "codex"), ("claude-code", "claude")):
        if _which(cli):
            _run([cli, "mcp", "remove", "trace"])
            done.append(HostResult(name, "removed"))
    try:
        _remove_opencode_trace()
        done.append(HostResult("opencode", "removed"))
    except (OSError, ValueError) as exc:
        done.append(HostResult("opencode", "failed", type(exc).__name__))
    _write_host_config("claude-desktop", done, "removed", lambda: _set_desktop("trace", disabled=True))
    _each_json_target(done, "removed", lambda path, key: _remove_json_entry(path, key, "trace"))
    return done
