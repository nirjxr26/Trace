import subprocess

import pytest

from trace_core.core.database.session import DatabaseSessionManager
from trace_core.updates.errors import UpdateError
from trace_core.updates.migration import backup_database

pytestmark = pytest.mark.unit


def test_pg_backup_invocation(tmp_path, monkeypatch):
    seen = {}

    def _fake_run(argv, **kwargs):
        if argv[0] == "icacls":
            return subprocess.CompletedProcess(argv, 0)
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        kwargs["stdout"].write(b"-- fake dump")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    mgr = DatabaseSessionManager("postgresql+psycopg://u:p@127.0.0.1:1/trace")
    out = backup_database(mgr, tmp_path / "backups")
    assert out.name.startswith("trace-backup-")
    assert out.suffix == ".sql"
    assert seen["argv"][0] == "pg_dump"
    assert "--clean" in seen["argv"]
    assert "--if-exists" in seen["argv"]
    assert seen["argv"][-1] == "postgresql://u@127.0.0.1:1/trace"
    assert ":p@" not in seen["argv"][1]
    assert seen["kwargs"]["env"]["PGPASSWORD"] == "p"
    assert seen["kwargs"]["timeout"] == 300
    assert seen["kwargs"]["check"] is True
    assert seen["kwargs"]["stderr"] == subprocess.DEVNULL


def test_pg_restore_is_single_transaction(tmp_path, monkeypatch):
    from trace_core.updates.migration import _restore_postgres

    backup = tmp_path / "backup.sql"
    backup.write_text("-- fake dump", encoding="utf-8")
    seen = {}

    def _fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    _restore_postgres(backup, "postgresql+psycopg://u:p@127.0.0.1:1/trace")
    assert seen["argv"][:4] == ["psql", "--single-transaction", "-v", "ON_ERROR_STOP=1"]
    assert seen["argv"][4] == "postgresql://u@127.0.0.1:1/trace"
    assert seen["argv"][-2:] == ["-f", "-"]
    assert seen["kwargs"]["env"]["PGPASSWORD"] == "p"
    assert seen["kwargs"]["check"] is True
    assert seen["kwargs"]["timeout"] == 600


def test_pg_backup_missing_binary_fails_closed(tmp_path, monkeypatch):
    def _boom(argv, **kwargs):
        if argv[0] != "pg_dump":
            return subprocess.CompletedProcess(argv, 0)
        raise FileNotFoundError("pg_dump not found")

    monkeypatch.setattr(subprocess, "run", _boom)
    mgr = DatabaseSessionManager("postgresql+psycopg://u:p@127.0.0.1:1/trace")
    with pytest.raises(UpdateError):
        backup_database(mgr, tmp_path / "backups")
