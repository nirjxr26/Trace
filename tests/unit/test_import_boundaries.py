"""Importing a helper must not pull the CLI in first and fail midway."""

import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "module",
    ["trace_core.imaging.stream", "trace_core.imaging.paths", "trace_core.cases.domain"],
)
def test_helpers_import_without_the_cli(module: str) -> None:
    result = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
