"""CLI tests for export bundle commands."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from trace_core.cases.dto import CaseCreateDto
from trace_core.cases.service import CaseService
from trace_core.cli.main import app
from trace_core.core import sealed_stream
from trace_core.core.cli.exit_codes import EXIT_LEDGER_BROKEN
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.sealed import MIN_KDF_ITERATIONS

pytestmark = pytest.mark.unit
runner = CliRunner()
PASSPHRASE = "correct horse battery staple"
RECEIPT_KEYS = {
    "path",
    "profile",
    "format",
    "filters",
    "records",
    "attachments",
    "first_seq",
    "last_seq",
    "tip_seq",
    "sha256",
    "key_id",
    "sealed",
    "kdf_iterations",
    "elapsed_seconds",
}


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sealed_stream, "KDF_ITERATIONS", MIN_KDF_ITERATIONS)


@pytest.fixture
def bound_db(session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch) -> DatabaseSessionManager:
    monkeypatch.setattr("trace_core.core.database.session.db_manager", session_manager)
    CaseService(session_manager).create_case(CaseCreateDto(title="Export CLI", lead_examiner="Ex"))
    return session_manager


def _create(out: Path, *args: str):  # type: ignore[no-untyped-def]
    return runner.invoke(app, ["export", "create", "--out", str(out), *args])


def test_create_lists_and_verifies_a_bundle(bound_db: DatabaseSessionManager, temp_storage_root: Path) -> None:
    exports = temp_storage_root / "exports"
    exports.mkdir()
    out = exports / "evidence.trcb"

    res = _create(out)
    assert res.exit_code == 0, res.stdout
    assert out.is_file()
    assert "audit_event=" in res.stdout
    assert "Sealed" in res.stdout

    verified = runner.invoke(app, ["export", "verify", str(out)])
    assert verified.exit_code == 0, verified.stdout
    assert "OK" in verified.stdout
    assert "audit-full" in verified.stdout

    listed = runner.invoke(app, ["export", "list"])
    assert listed.exit_code == 0, listed.stdout
    assert "evidence.trcb" in listed.stdout

    listed_json = runner.invoke(app, ["export", "list", "--output", "json"])
    assert listed_json.exit_code == 0, listed_json.stdout
    entries = json.loads(listed_json.stdout)
    assert [entry["name"] for entry in entries] == ["evidence.trcb"]
    assert set(entries[0]) == {"name", "size", "sealed", "modified"}


def test_verify_tampered_bundle_exits_ledger_broken(bound_db: DatabaseSessionManager, tmp_path: Path) -> None:
    out = tmp_path / "tampered.trcb"
    assert _create(out).exit_code == 0
    out.write_bytes(out.read_bytes() + b"x")

    res = runner.invoke(app, ["export", "verify", str(out)])
    assert res.exit_code == EXIT_LEDGER_BROKEN
    assert "FAILED" in res.stdout
    assert "Trailing bytes after footer" in res.stdout


def test_create_encrypts_with_env_passphrase_and_decrypts(
    bound_db: DatabaseSessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRACE_EXPORT_PASSPHRASE", PASSPHRASE)
    out = tmp_path / "sealed.trcb"

    res = _create(out, "--encrypt")
    assert res.exit_code == 0, res.stdout
    assert out.read_bytes().startswith(sealed_stream.MAGIC)
    assert "Sealed" in res.stdout
    assert "KDF iterations" in res.stdout

    monkeypatch.delenv("TRACE_EXPORT_PASSPHRASE")
    plain = tmp_path / "plain.trcb"
    decrypted = runner.invoke(app, ["export", "decrypt", str(out), "--out", str(plain)], input=PASSPHRASE + "\n")
    assert decrypted.exit_code == 0, decrypted.stdout
    assert plain.is_file()
    assert not plain.read_bytes().startswith(sealed_stream.MAGIC)

    verified = runner.invoke(app, ["export", "verify", str(plain)])
    assert verified.exit_code == 0, verified.stdout


def test_extract_without_filters_exits_non_zero(bound_db: DatabaseSessionManager, tmp_path: Path) -> None:
    res = _create(tmp_path / "extract.trcb", "--profile", "audit-extract")
    assert res.exit_code != 0
    assert "at least one filter is required" in res.stdout


def test_create_json_output_shape(bound_db: DatabaseSessionManager, tmp_path: Path) -> None:
    res = _create(tmp_path / "json.trcb", "--output", "json")
    assert res.exit_code == 0, res.stdout
    payload = json.loads(res.stdout)
    assert set(payload) == RECEIPT_KEYS
    assert payload["profile"] == "audit-full"
    assert payload["format"] == "trace-bundle"
    assert payload["records"]["audit_event"] >= 1
    assert payload["sealed"] is False
    assert payload["kdf_iterations"] is None
    assert payload["sha256"]
