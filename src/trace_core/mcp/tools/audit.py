from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context

from trace_core.audit.domain import AuditAction
from trace_core.audit.dto import AuditFilterDto, VerifyResultDto
from trace_core.audit.service import AuditService
from trace_core.mcp import services
from trace_core.mcp.constants import (
    TOOL_AUDIT_DECRYPT,
    TOOL_AUDIT_EXPORT,
    TOOL_AUDIT_GET,
    TOOL_AUDIT_KEYS_INIT,
    TOOL_AUDIT_KEYS_LIST,
    TOOL_AUDIT_KEYS_ROTATE,
    TOOL_AUDIT_LIST,
    TOOL_AUDIT_VERIFY,
)
from trace_core.mcp.schemas import (
    AuditDecryptArgs,
    AuditExportArgs,
    BundleFilename,
    CaseNumber,
    ConfirmText,
    Detail,
    KeyArgs,
    KeyConfirm,
    KeyLabel,
    KeyRotateArgs,
    Limit,
    Offset,
    Search,
    Seq,
    ShortText,
    checked,
)
from trace_core.mcp.serialize import to_result
from trace_core.mcp.server import ServerContext, execute, mcp_tool
from trace_core.mcp.tools import DESTRUCTIVE, READ_ONLY, WRITE


@dataclass(frozen=True)
class AuditListRequest:
    case_number: str | None = None
    action: AuditAction | None = None
    actor: str | None = None
    device_serial: str | None = None
    search: str | None = None
    before_seq: int | None = None
    after_seq: int | None = None
    detail: str = "summary"
    limit: int = 50
    offset: int = 0


def register(server: MCPServer, ctx: ServerContext) -> None:
    _register_ledger(server, ctx)
    _register_bundles(server, ctx)
    _register_keys(server, ctx)


def _register_ledger(server: MCPServer, ctx: ServerContext) -> None:
    @mcp_tool(server, TOOL_AUDIT_LIST, annotations=READ_ONLY, description="List audit ledger events.")
    def trace_audit_list(
        case_number: CaseNumber | None = None,
        action: AuditAction | None = None,
        actor: ShortText = None,
        device_serial: ShortText = None,
        search: Search = None,
        before_seq: Seq | None = None,
        after_seq: Seq | None = None,
        detail: Detail = "summary",
        limit: Limit = 50,
        offset: Offset = 0,
    ) -> dict:
        request = AuditListRequest(
            case_number=case_number,
            action=action,
            actor=actor,
            device_serial=device_serial,
            search=search,
            before_seq=before_seq,
            after_seq=after_seq,
            detail=detail,
            limit=limit,
            offset=offset,
        )
        return execute(ctx, TOOL_AUDIT_LIST, lambda: _list(ctx, request))

    @mcp_tool(server, TOOL_AUDIT_GET, annotations=READ_ONLY, description="Get one audit event by sequence number.")
    def trace_audit_get(seq: Seq) -> dict:
        return execute(ctx, TOOL_AUDIT_GET, lambda: _get(ctx, seq))

    @mcp_tool(server, TOOL_AUDIT_VERIFY, annotations=READ_ONLY, description="Verify the audit ledger hash chain.")
    async def trace_audit_verify(mcp_ctx: Context) -> dict:
        return await _run_verify(ctx, mcp_ctx)


def _register_bundles(server: MCPServer, ctx: ServerContext) -> None:
    @mcp_tool(
        server,
        TOOL_AUDIT_EXPORT,
        annotations=WRITE,
        description="Export a signed JSONL ledger bundle to the configured export directory.",
    )
    def trace_audit_export(
        filename: BundleFilename,
        encrypt: bool = False,
        overwrite: bool = False,
        confirm: ConfirmText = None,
    ) -> dict:
        return execute(ctx, TOOL_AUDIT_EXPORT, lambda: _export(ctx, filename, encrypt, overwrite, confirm))

    @mcp_tool(
        server,
        TOOL_AUDIT_DECRYPT,
        annotations=WRITE,
        description="Decrypt a sealed ledger bundle from the configured export directory.",
    )
    def trace_audit_decrypt(
        filename: BundleFilename,
        overwrite: bool = False,
        confirm: ConfirmText = None,
    ) -> dict:
        return execute(ctx, TOOL_AUDIT_DECRYPT, lambda: _decrypt(filename, overwrite, confirm))


def _register_keys(server: MCPServer, ctx: ServerContext) -> None:
    @mcp_tool(
        server,
        TOOL_AUDIT_KEYS_INIT,
        annotations=DESTRUCTIVE,
        description="Create and activate an Ed25519 signing key. Admin only.",
    )
    def trace_audit_keys_init(label: KeyLabel = "default") -> dict:
        return execute(ctx, TOOL_AUDIT_KEYS_INIT, lambda: _keys_init(ctx, label))

    @mcp_tool(
        server,
        TOOL_AUDIT_KEYS_ROTATE,
        annotations=DESTRUCTIVE,
        description="Rotate the signing key after confirming the active key id. Admin only.",
    )
    def trace_audit_keys_rotate(label: KeyLabel = "default", confirm: KeyConfirm = "") -> dict:
        return execute(ctx, TOOL_AUDIT_KEYS_ROTATE, lambda: _keys_rotate(ctx, label, confirm))

    @mcp_tool(
        server, TOOL_AUDIT_KEYS_LIST, annotations=READ_ONLY, description="List public signing keys and their status."
    )
    def trace_audit_keys_list() -> dict:
        return execute(ctx, TOOL_AUDIT_KEYS_LIST, lambda: _keys_list())


def _progress_bridge(mcp_ctx: Context) -> Callable[[int], None]:
    async def report(count: int) -> None:
        await mcp_ctx.report_progress(count, None, f"Verified {count} events")

    def progress(count: int) -> None:
        anyio.from_thread.run(report, count)

    return progress


async def _run_verify(ctx: ServerContext, mcp_ctx: Context) -> Any:
    await mcp_ctx.report_progress(0, None, "Scanning ledger")
    progress = _progress_bridge(mcp_ctx)

    def work() -> Any:
        return execute(ctx, TOOL_AUDIT_VERIFY, lambda: _verify(ctx, progress))

    payload = await anyio.to_thread.run_sync(work)
    details = payload.structured_content or {}
    if payload.is_error:
        message = "Verification failed"
    elif details.get("is_valid") is True:
        message = "Verified"
    elif details.get("is_valid") is False:
        message = "Verification found problems"
    else:
        message = "Verification finished"
    await mcp_ctx.report_progress(details.get("events_verified", 0), None, message)
    return payload


def _list(ctx: ServerContext, request: AuditListRequest) -> dict:
    filter_dto = AuditFilterDto(
        case_number=request.case_number,
        action=request.action,
        actor=request.actor,
        device_serial=request.device_serial,
        search=request.search,
        before_seq=request.before_seq,
        after_seq=request.after_seq,
        limit=request.limit,
        offset=request.offset,
    )
    service = AuditService(ctx.session_manager)
    items = service.list_events(filter_dto) if request.detail == "full" else service.list_event_summaries(filter_dto)
    return to_result(
        {
            "items": [item.model_dump(mode="json") for item in items],
            "pagination": {
                "limit": request.limit,
                "offset": request.offset,
                "returned": len(items),
                "total": service.count_events(filter_dto),
            },
        }
    )


def _get(ctx: ServerContext, seq: int) -> dict:
    return to_result(AuditService(ctx.session_manager).get_by_seq(seq).model_dump(mode="json"))


def _verify_summary(result: VerifyResultDto) -> str:
    if result.is_valid:
        if not result.events_verified:
            return "Ledger valid: no events recorded yet."
        return f"Ledger valid: {result.events_verified} events verified (seq {result.first_seq}-{result.last_seq})."
    at = f" at seq {result.first_mismatch_seq}" if result.first_mismatch_seq is not None else ""
    kind = f" ({result.mismatch_type})" if result.mismatch_type else ""
    lines = [
        f"Ledger INVALID: verification failed{at}{kind}. {result.events_verified} events verified before the failure."
    ]
    if result.mismatch_type == "signature":
        lines.append(
            "The active signing key may not match the key that signed this record. "
            "Run `trace audit verify` on the workstation; do not edit the ledger."
        )
    if result.sequence_gaps:
        lines.append(f"Sequence gaps: {result.sequence_gaps}.")
    return " ".join(lines)


def _verify(ctx: ServerContext, on_progress: Callable[[int], None] | None = None) -> dict:
    result = AuditService(ctx.session_manager).verify(on_progress=on_progress)
    payload = result.model_dump(mode="json")
    payload["summary"] = _verify_summary(result)
    return to_result(payload)


def _export(ctx: ServerContext, filename: str, encrypt: bool, overwrite: bool, confirm: str | None) -> dict:
    checked(AuditExportArgs, {"filename": filename, "encrypt": encrypt, "overwrite": overwrite, "confirm": confirm})
    return to_result(services.export_bundle(ctx.session_manager, filename, encrypt, overwrite))


def _decrypt(filename: str, overwrite: bool, confirm: str | None) -> dict:
    checked(AuditDecryptArgs, {"filename": filename, "overwrite": overwrite, "confirm": confirm})
    return to_result(services.decrypt_bundle(filename, overwrite))


def _keys_init(ctx: ServerContext, label: str) -> dict:
    checked(KeyArgs, {"label": label})
    return to_result(services.keys_init(ctx.session_manager, label))


def _keys_rotate(ctx: ServerContext, label: str, confirm: str) -> dict:
    checked(KeyRotateArgs, {"label": label, "confirm": confirm})
    return to_result(services.keys_rotate(ctx.session_manager, label, confirm))


def _keys_list() -> dict:
    return to_result(services.keys_list())
