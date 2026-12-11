import json
from collections.abc import Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError

from trace_core.mcp.errors import ToolFailure
from trace_core.mcp.server import ServerContext, Span, instrumented, mapped_error

_AUDIT_RESOURCE_LIMIT = 50
_AUDIT_RESOURCE_OFFSET = 0
_DEVICE_HISTORY_LIMIT = 50


def _resource(ctx: ServerContext, name: str, operation: Callable[[], object]) -> str:
    span = Span()
    try:
        with instrumented(ctx, name, "resource", span):
            return json.dumps(operation(), ensure_ascii=False, separators=(",", ":"))
    except Exception as exc:
        mapped = mapped_error(span, exc)
        raise ResourceError(f"{mapped['code']}: {mapped['message']} [{span.correlation_id}]") from None


def _audit_seq(seq: str) -> int:
    try:
        return int(seq)
    except ValueError:
        raise ToolFailure("VALIDATION", "seq must be an integer.") from None


def register(server: MCPServer, ctx: ServerContext) -> None:
    from trace_core.mcp.tools.audit import AuditListRequest
    from trace_core.mcp.tools.audit import _get as audit_get
    from trace_core.mcp.tools.audit import _list as audit_list
    from trace_core.mcp.tools.cases import _get as case_get
    from trace_core.mcp.tools.devices import _history as device_history
    from trace_core.mcp.tools.export import _list as export_list
    from trace_core.mcp.tools.system import _status as system_status

    @server.resource("trace://system/status", name="Trace status", mime_type="application/json")
    def status() -> str:
        return _resource(ctx, "trace://system/status", lambda: system_status(ctx))

    @server.resource("trace://exports", name="Export bundles", mime_type="application/json")
    def exports() -> str:
        return _resource(ctx, "trace://exports", export_list)

    @server.resource("trace://cases/{number}", name="Case dossier", mime_type="application/json")
    def case(number: str) -> str:
        return _resource(ctx, f"trace://cases/{number}", lambda: case_get(ctx, number))

    @server.resource("trace://cases/{number}/audit", name="Case audit events", mime_type="application/json")
    def case_audit(number: str) -> str:
        request = AuditListRequest(
            case_number=number,
            limit=_AUDIT_RESOURCE_LIMIT,
            offset=_AUDIT_RESOURCE_OFFSET,
        )
        return _resource(ctx, f"trace://cases/{number}/audit", lambda: audit_list(ctx, request))

    @server.resource("trace://audit/{seq}", name="Audit event", mime_type="application/json")
    def audit_event(seq: str) -> str:
        return _resource(ctx, f"trace://audit/{seq}", lambda: audit_get(ctx, _audit_seq(seq)))

    @server.resource("trace://devices/{serial}/history", name="Device history", mime_type="application/json")
    def history(serial: str) -> str:
        return _resource(
            ctx, f"trace://devices/{serial}/history", lambda: device_history(ctx, serial, _DEVICE_HISTORY_LIMIT)
        )
