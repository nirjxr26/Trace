import json

import pytest
from typer.testing import CliRunner

from trace_core.cli.main import app

pytestmark = pytest.mark.unit


def test_cache_invalidates_on_content_change(signed_release, temp_storage_root, monkeypatch):
    from trace_core.core.settings import settings

    _, manifest_path, _, _ = signed_release(version="1.5.0")
    _, manifest_path_2, _, _ = signed_release(version="1.6.0")
    monkeypatch.setattr(settings, "update_manifest", str(manifest_path))
    runner = CliRunner()
    first = runner.invoke(app, ["update", "check", "--output", "json"])
    assert first.exit_code == 0
    assert json.loads(first.stdout)["target"] == "1.5.0"
    manifest_path.write_bytes(manifest_path_2.read_bytes())
    second = runner.invoke(app, ["update", "check", "--output", "json"])
    assert second.exit_code == 0
    assert json.loads(second.stdout)["target"] == "1.6.0"


def test_non_dict_cached_payload_is_ignored(temp_storage_root) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core.clock import now_utc
    from trace_core.updates import cache

    target = cache.cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"checked_at": now_utc().timestamp(), "payload": "not-a-dict"}),
        encoding="utf-8",
    )
    assert cache.read_check_cache() is None


def test_structlog_is_bound_to_stderr_not_stdout(capsys) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core.logging import configure_logging, get_logger

    configure_logging()
    get_logger().info("stderr probe")
    captured = capsys.readouterr()
    assert "stderr probe" in captured.err
    assert "stderr probe" not in captured.out


def test_stale_cache_not_served_for_changed_file(signed_release, temp_storage_root, monkeypatch):
    from trace_core.core.settings import settings
    from trace_core.updates import cache as check_cache

    _, manifest_path, _, _ = signed_release(version="1.5.0")
    monkeypatch.setattr(settings, "update_manifest", str(manifest_path))
    runner = CliRunner()
    runner.invoke(app, ["update", "check", "--output", "json"])
    raw = manifest_path.read_bytes()
    manifest_path.write_bytes(raw + b" ")
    cached = check_cache.read_check_cache()
    assert cached is None or not check_cache.cache_valid_for(cached, str(manifest_path), "stable")
