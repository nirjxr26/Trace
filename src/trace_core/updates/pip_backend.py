"""pip backend for venv layouts. Single source for wheel install/proof/rollback.

Scope: the file-tree updater (stage/activate/rollback pointers) cannot swap code
inside a virtualenv — the venv runs whatever pip put in site-packages. On venv
layouts the verified wheel is therefore pip-installed; frozen layouts keep the
file-tree path and never touch this module. Editable installs converge to wheel
installs on first update; that is intended for release machines.
"""

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from trace_core.updates.errors import UpdateError
from trace_core.updates.manifest import ReleaseManifest
from trace_core.updates.redaction import redact_url_credentials

_PIP_TIMEOUT_SECONDS = 300
_PROOF_TIMEOUT_SECONDS = 120
_VERSION_PROBE = "from trace_core.core.settings import settings; print('TRACE_VERSION=' + settings.version)"

_PIP_ENV_DENYLIST = (
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_FIND_LINKS",
    "PIP_TRUSTED_HOST",
    "PIP_CERT",
    "PIP_CLIENT_CERT",
    "PIP_CONFIG_FILE",
    "PIP_REQUIRE_VIRTUALENV",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)


def _pip_env() -> dict[str, str]:
    """Process environment with the variables that can redirect or unverify an install removed."""
    return {k: v for k, v in os.environ.items() if k not in _PIP_ENV_DENYLIST}


def _redact(text: str) -> str:
    """Strip inline URL credentials before the text reaches a console or the history table.

    Applied before truncation so a sliced-off password cannot survive as a fragment.
    """
    return redact_url_credentials(text)


def venv_python() -> Path | None:
    """Interpreter owning the install, or None outside a venv (frozen/system)."""
    exe = Path(sys.executable)
    if sys.prefix == getattr(sys, "base_prefix", sys.prefix) or not exe.exists():
        return None
    return exe


def _layout_for(artifact_path: str | Path, python: Path | None) -> bool:
    return Path(artifact_path).suffix == ".whl" and python is not None


def pip_layout_for(artifact_path: str | Path) -> bool:
    """True when the staged artifact upgrades via pip: a wheel inside a venv."""
    return _layout_for(artifact_path, venv_python())


@dataclass(frozen=True)
class _QuietRun:
    returncode: int | None
    stdout: str
    stderr: str

    @property
    def started(self) -> bool:
        return self.returncode is not None

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _run_quiet(cmd: list[str], timeout: int) -> _QuietRun:
    """Run and capture. An unstartable process is an explicit outcome, not None."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, env=_pip_env())
    except (OSError, subprocess.SubprocessError):
        return _QuietRun(None, "", "")
    return _QuietRun(proc.returncode, proc.stdout or "", proc.stderr or "")


def pip_install_wheel(python: Path, wheel: Path) -> None:
    """Install a verified wheel into its venv. Code-only: deps ride fresh installs."""
    run = _run_quiet([str(python), "-m", "pip", "install", "--no-deps", str(wheel)], _PIP_TIMEOUT_SECONDS)
    if not run.started:
        raise UpdateError(f"pip install failed to start for {wheel.name}")
    if not run.ok:
        tail = _redact(run.stderr or run.stdout).strip()[-2000:]
        raise UpdateError(f"pip install failed (exit {run.returncode}): {tail}")


def pip_installed_version(python: Path | None = None) -> str | None:
    """Version string the venv actually imports, or None when unverifiable.

    The probe prints a TRACE_VERSION= sentinel because settings import logs
    warnings to stdout on stock installs; first-token parsing read the date.
    Isolated (`-I`) so cwd/PYTHONPATH can never shadow site-packages.
    """
    target = python or venv_python()
    if target is None:
        return None
    run = _run_quiet([str(target), "-I", "-c", _VERSION_PROBE], _PROOF_TIMEOUT_SECONDS)
    if not run.ok:
        return None
    for token in run.stdout.strip().split():
        if token.startswith("TRACE_VERSION="):
            return token.partition("=")[2] or None
    return None


def pip_health(manifest: ReleaseManifest, staged: Path | None) -> bool:
    """True when no pip proof is required or the venv imports the target.

    A flipped pointer over stale code is a lying update, so a version mismatch
    here must fail the health gate in the lifecycle.
    """
    if staged is None:
        return True
    python = venv_python()
    if not _layout_for(staged, python):
        return True
    return pip_installed_version(python) == manifest.version


def restore_release(base: str | Path, version: str) -> bool:
    """Pip-install the retained wheel for a previous release. True if attempted.

    No wheel staged (frozen layout) or no venv: no-op returning False, and the
    existing pointer-flip rollback stands alone as before.
    """
    candidates = sorted((Path(base) / "releases" / version).glob("*.whl"))
    if not candidates:
        return False
    if len(candidates) > 1:
        raise UpdateError(f"ambiguous previous wheels for {version}; refusing to guess")
    python = venv_python()
    if python is None:
        return False
    pip_install_wheel(python, candidates[0])
    return True
