import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

from trace_core.bundles.receipt import BundleReceipt, BundleVerdict
from trace_core.bundles.selection import BundleQuery
from trace_core.bundles.service import (
    ExportRequest,
    _plain_destination,
    decrypt_bundle,
    export_bundle,
    list_bundles,
    verify_bundle,
)
from trace_core.core.errors import ValidationError
from trace_core.core.fs import check_contained, ensure_dir
from trace_core.core.operators import require_mutator
from trace_core.core.settings import settings
from trace_core.mcp.constants import (
    TOOL_EXPORT_CREATE,
    TOOL_EXPORT_DECRYPT,
    TOOL_EXPORT_LIST,
    TOOL_EXPORT_VERIFY,
)
from trace_core.mcp.errors import ToolFailure
from trace_core.mcp.schemas import (
    BundleFilename,
    ExportConfirm,
    ExportCreateArgs,
    ExportDecryptArgs,
    ExportFilters,
    ExportFormat,
    ExportProfile,
    ExportVerifyArgs,
    checked,
)
from trace_core.mcp.serialize import to_result
from trace_core.mcp.server import ServerContext, execute, mcp_tool
from trace_core.mcp.tools import READ_ONLY, WRITE

_PASSPHRASE_ENV = "TRACE_EXPORT_PASSPHRASE"
_PASSPHRASE_MISSING = f"{_PASSPHRASE_ENV} is not set on this MCP server."


def register(server: MCPServer, ctx: ServerContext) -> None:
    @mcp_tool(
        server,
        TOOL_EXPORT_CREATE,
        annotations=WRITE,
        description="Create an export bundle in the configured export directory.",
    )
    def trace_export_create(
        filename: BundleFilename,
        profile: ExportProfile = "audit-full",
        format: ExportFormat = "bundle",
        filters: ExportFilters | None = None,
        encrypt: bool = False,
        gzip: bool = False,
        include_artifacts: bool = False,
        overwrite: bool = False,
        confirm: ExportConfirm = None,
    ) -> dict:
        return execute(
            ctx,
            TOOL_EXPORT_CREATE,
            lambda: _create(
                ctx,
                filename=filename,
                profile=profile,
                format=format,
                filters=filters,
                encrypt=encrypt,
                gzip=gzip,
                include_artifacts=include_artifacts,
                overwrite=overwrite,
                confirm=confirm,
            ),
        )

    @mcp_tool(
        server,
        TOOL_EXPORT_LIST,
        annotations=READ_ONLY,
        description="List files in the configured export directory.",
    )
    def trace_export_list() -> dict:
        return execute(ctx, TOOL_EXPORT_LIST, _list)

    @mcp_tool(
        server,
        TOOL_EXPORT_VERIFY,
        annotations=READ_ONLY,
        description="Verify an export bundle in the configured export directory.",
    )
    def trace_export_verify(path: BundleFilename) -> dict:
        return execute(ctx, TOOL_EXPORT_VERIFY, lambda: _verify(path))

    @mcp_tool(
        server,
        TOOL_EXPORT_DECRYPT,
        annotations=WRITE,
        description="Decrypt an export bundle from the configured export directory.",
    )
    def trace_export_decrypt(
        filename: BundleFilename,
        overwrite: bool = False,
        confirm: ExportConfirm = None,
    ) -> dict:
        return execute(ctx, TOOL_EXPORT_DECRYPT, lambda: _decrypt(filename, overwrite, confirm))


def _export_root(*, create: bool = False) -> Path:
    root = Path(settings.storage_root) / "exports"
    return ensure_dir(root) if create else root


def _passphrase() -> str | None:
    return os.environ.get(_PASSPHRASE_ENV) or None


def _contained(filename: str, *, what: str, create: bool = False) -> Path:
    root = _export_root(create=create)
    try:
        return check_contained(root / filename, root, what=what)
    except ValueError as exc:
        raise ToolFailure("VALIDATION", str(exc)) from exc


def _query(filters: ExportFilters | None) -> BundleQuery | None:
    if filters is None:
        return None
    return BundleQuery(
        case_number=filters.case_number,
        action=filters.action,
        actor=filters.actor,
        device_serial=filters.device_serial,
        since=filters.since,
        until=filters.until,
        from_seq=filters.from_seq,
        to_seq=filters.to_seq,
    )


def _receipt_payload(receipt: BundleReceipt) -> dict[str, Any]:
    data: dict[str, Any] = asdict(receipt)
    data["name"] = Path(data.pop("path")).name
    return to_result(data)


def _verdict_payload(verdict: BundleVerdict) -> dict[str, Any]:
    return to_result(asdict(verdict))


def _create(ctx: ServerContext, **values: Any) -> dict[str, Any]:
    args = checked(ExportCreateArgs, values)
    with ctx.session_manager.session() as session:
        require_mutator(session, action="export bundles")
    passphrase = _passphrase()
    if args.encrypt and passphrase is None:
        raise ToolFailure("VALIDATION", _PASSPHRASE_MISSING)
    target = _contained(args.filename, what="export destination", create=True)
    if target.exists() and not args.overwrite:
        raise ValidationError(f"Refusing to overwrite existing file: {args.filename} (set overwrite and confirm)")
    receipt = export_bundle(
        ctx.session_manager,
        ExportRequest(
            profile=args.profile,
            query=_query(args.filters),
            format=args.format,
            encrypt=args.encrypt,
            gzip=args.gzip,
            include_artifacts=args.include_artifacts,
            out=target,
            passphrase=passphrase if args.encrypt else None,
        ),
    )
    return _receipt_payload(receipt)


def _list() -> dict[str, Any]:
    return to_result({"items": list_bundles(_export_root())})


def _verify(path: str) -> dict[str, Any]:
    args = checked(ExportVerifyArgs, {"path": path})
    target = _contained(args.path, what="bundle path")
    return _verdict_payload(verify_bundle(target, _passphrase()))


def _decrypt(filename: str, overwrite: bool, confirm: str | None) -> dict[str, Any]:
    args = checked(ExportDecryptArgs, {"filename": filename, "overwrite": overwrite, "confirm": confirm})
    source = _contained(args.filename, what="bundle source")
    destination = _contained(_plain_destination(source).name, what="decrypt destination", create=True)
    receipt = decrypt_bundle(source, out=destination, passphrase=_passphrase(), force=args.overwrite)
    return _receipt_payload(receipt)
