import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import structlog
from mcp.server import MCPServer
from pydantic import ConfigDict

from trace_core import __version__
from trace_core.audit.builder import command_context
from trace_core.core.database.session import DatabaseSessionManager, db_manager
from trace_core.mcp import MCP_PROTOCOL_VERSION, SERVER_NAME
from trace_core.mcp.errors import is_error_exception, map_error, result
from trace_core.mcp.identity import active_operator


class ServerContext:
    def __init__(self, session_manager: DatabaseSessionManager, transport: str) -> None:
        self.session_manager = session_manager
        self.transport = transport
        self.version = __version__
        self.protocol_version = MCP_PROTOCOL_VERSION
        self.install_lock = threading.BoundedSemaphore(1)


def build_server(session_manager: DatabaseSessionManager | None = None, *, transport: str = "stdio") -> MCPServer:
    from trace_core.mcp import prompts, resources
    from trace_core.mcp.tools import register_all

    manager = session_manager or db_manager
    server = MCPServer(SERVER_NAME, version=__version__)
    ctx = ServerContext(manager, transport)
    register_all(server, ctx)
    resources.register(server, ctx)
    prompts.register(server)
    return server


def mcp_tool(
    server: MCPServer, name: str, *, annotations: Any, description: str
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    decorator = server.tool(name=name, description=description, annotations=annotations)

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        wrapped = decorator(fn)
        tool = server._tool_manager.get_tool(name)
        if tool is None:
            raise RuntimeError(f"tool {name} was not registered")
        base_model = tool.fn_metadata.arg_model
        strict_model = type(
            f"{name}StrictArguments",
            (base_model,),
            {"model_config": ConfigDict(extra="forbid", arbitrary_types_allowed=True)},
        )
        tool.fn_metadata.arg_model = strict_model
        tool.parameters["additionalProperties"] = False
        return wrapped

    return register


@dataclass
class Span:
    correlation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.monotonic)
    operator: str = "unknown"
    outcome: str = "ok"
    error_code: str = ""
    mapped: dict[str, Any] | None = None


@contextmanager
def instrumented(ctx: ServerContext, label: str, kind: Literal["tool", "resource"], span: Span) -> Iterator[Span]:
    logger = structlog.get_logger()
    command = f"mcp {label}" if kind == "tool" else f"mcp resource {label}"
    try:
        with command_context(command):
            operator = active_operator(ctx.session_manager)
            span.operator = f"{operator.name}@{operator.host}"
            yield span
    except Exception as exc:
        counts_as_error = is_error_exception(exc)
        span.outcome = "error" if counts_as_error else "ok"
        span.mapped = map_error(exc, span.correlation_id)
        span.error_code = span.mapped["code"] if counts_as_error else ""
        if kind == "tool":
            logger.error(
                "mcp_tool_failure",
                tool=label,
                correlation_id=span.correlation_id,
                error_code=span.error_code,
                error_type=type(exc).__name__,
            )
        raise
    finally:
        logger.info(
            "mcp_tool_call" if kind == "tool" else "mcp_resource_read",
            **({"tool": label} if kind == "tool" else {"resource": label}),
            correlation_id=span.correlation_id,
            operator=span.operator,
            duration_ms=int((time.monotonic() - span.started) * 1000),
            outcome=span.outcome,
            error_code=span.error_code,
        )


def mapped_error(span: Span, exc: Exception) -> dict[str, Any]:
    return span.mapped or map_error(exc, span.correlation_id)


def execute(ctx: ServerContext, tool: str, operation: Callable[[], dict[str, Any]]) -> Any:
    span = Span()
    try:
        with instrumented(ctx, tool, "tool", span):
            payload = operation()
        return result(payload)
    except Exception as exc:
        return result(mapped_error(span, exc), is_error=is_error_exception(exc))
