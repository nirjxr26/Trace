import asyncio
import json
from pathlib import Path
from typing import cast

import pytest
from harness import ClientHarness  # type: ignore[import-not-found]
from mcp import Client
from mcp.types import CallToolResult, TextContent

from trace_core.core import sealed_stream
from trace_core.core.sealed import MIN_KDF_ITERATIONS
from trace_core.core.settings import settings

PASSPHRASE = "export-test-passphrase"


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sealed_stream, "KDF_ITERATIONS", MIN_KDF_ITERATIONS)


def _root() -> Path:
    return Path(settings.storage_root) / "exports"


def _create(client: ClientHarness, **overrides: object) -> CallToolResult:
    arguments: dict[str, object] = {"profile": "audit-full", "filename": "full.trcb"}
    arguments.update(overrides)
    return cast(CallToolResult, client.call("trace_export_create", arguments))


def _text(response: CallToolResult) -> str:
    return cast(TextContent, response.content[0]).text


def test_export_create_and_list(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    created = _create(mcp_client)
    assert created.is_error is False
    payload = created.structured_content
    assert payload["name"] == "full.trcb"
    assert payload["profile"] == "audit-full"
    assert payload["format"] == "trace-bundle"
    assert payload["records"]["system"] == 1
    assert (_root() / "full.trcb").is_file()

    listed = mcp_client.call("trace_export_list")
    assert listed.is_error is False
    assert [entry["name"] for entry in listed.structured_content["items"]] == ["full.trcb"]


def test_export_verify_ok(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    assert _create(mcp_client).is_error is False
    verdict = mcp_client.call("trace_export_verify", {"path": "full.trcb"})
    assert verdict.is_error is False
    assert verdict.structured_content["ok"] is True
    assert verdict.structured_content["records_checked"] >= 1


def test_export_verify_reports_tampered_bundle(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    assert _create(mcp_client, filename="tamper.trcb").is_error is False
    target = _root() / "tamper.trcb"
    raw = bytearray(target.read_bytes())
    index = raw.rfind(b'"kind"')
    assert index != -1
    raw[index + 1] = ord("X")
    target.write_bytes(bytes(raw))

    verdict = mcp_client.call("trace_export_verify", {"path": "tamper.trcb"})
    assert verdict.is_error is False
    assert verdict.structured_content["ok"] is False
    assert verdict.structured_content["first_problem"]


def test_export_decrypt_round_trip(
    mcp_client: ClientHarness, temp_storage_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRACE_EXPORT_PASSPHRASE", PASSPHRASE)
    created = _create(mcp_client, filename="sealed.trcb", encrypt=True)
    assert created.is_error is False
    assert created.structured_content["sealed"] is True

    decrypted = mcp_client.call("trace_export_decrypt", {"filename": "sealed.trcb"})
    assert decrypted.is_error is False
    plain = _root() / "sealed.trcb.jsonl"
    assert plain.is_file()
    verdict = mcp_client.call("trace_export_verify", {"path": plain.name})
    assert verdict.is_error is False
    assert verdict.structured_content["ok"] is True


def test_export_encrypt_requires_passphrase(
    mcp_client: ClientHarness, temp_storage_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRACE_EXPORT_PASSPHRASE", raising=False)
    response = _create(mcp_client, encrypt=True)
    assert response.is_error is True
    assert "VALIDATION" in _text(response)


def test_export_rejects_path_traversal(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    created = _create(mcp_client, filename="../escape.trcb")
    assert created.is_error is True
    assert "VALIDATION" in _text(created)
    assert not (Path(temp_storage_root) / "escape.trcb").exists()

    verified = mcp_client.call("trace_export_verify", {"path": "../escape.trcb"})
    assert verified.is_error is True
    assert "VALIDATION" in _text(verified)


def test_export_create_applies_filters(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    created = _create(
        mcp_client,
        filename="extract.trcb",
        profile="audit-extract",
        filters={"from_seq": 1},
    )
    assert created.is_error is False
    assert created.structured_content["filters"] == {"from_seq": 1}


def test_export_decrypt_requires_passphrase(
    mcp_client: ClientHarness, temp_storage_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRACE_EXPORT_PASSPHRASE", PASSPHRASE)
    assert _create(mcp_client, filename="locked.trcb", encrypt=True).is_error is False
    monkeypatch.delenv("TRACE_EXPORT_PASSPHRASE", raising=False)
    response = mcp_client.call("trace_export_decrypt", {"filename": "locked.trcb"})
    assert response.is_error is True
    assert "VALIDATION" in _text(response)


def test_export_overwrite_requires_filename_confirm(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    assert _create(mcp_client, filename="over.trcb").is_error is False
    blocked = _create(mcp_client, filename="over.trcb", overwrite=True)
    assert blocked.is_error is True
    assert "VALIDATION" in _text(blocked)
    allowed = _create(mcp_client, filename="over.trcb", overwrite=True, confirm="over.trcb")
    assert allowed.is_error is False


def test_exports_resource_lists_bundles(mcp_client: ClientHarness, temp_storage_root: Path) -> None:
    assert _create(mcp_client).is_error is False

    async def run() -> str:
        async with Client(mcp_client.server) as client:
            contents = (await client.read_resource("trace://exports")).contents
            text = getattr(contents[0], "text", None)
            assert isinstance(text, str)
            return text

    payload = json.loads(asyncio.run(run()))
    assert [entry["name"] for entry in payload["items"]] == ["full.trcb"]


@pytest.mark.parametrize("fmt", ["legacy", "csv", "html", "json", "jsonl"])
def test_encrypted_plain_formats_never_publish(
    mcp_client: ClientHarness, temp_storage_root: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    monkeypatch.setenv("TRACE_EXPORT_PASSPHRASE", PASSPHRASE)
    response = _create(mcp_client, format=fmt, encrypt=True)
    assert response.is_error
    assert not (_root() / "full.trcb").exists()
