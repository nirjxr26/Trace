from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from trace_core.mcp.server import ServerContext

_ANNOTATION_SPECS: dict[str, tuple[bool, bool, bool, bool]] = {
    "READ_ONLY": (True, False, True, False),
    "OPEN_WORLD_READ": (True, False, True, True),
    "WRITE": (False, False, False, False),
    "DESTRUCTIVE": (False, True, False, False),
}


def _annotation(name: str) -> ToolAnnotations:
    read_only, destructive, idempotent, open_world = _ANNOTATION_SPECS[name]
    return ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )


READ_ONLY = _annotation("READ_ONLY")
OPEN_WORLD_READ = _annotation("OPEN_WORLD_READ")
WRITE = _annotation("WRITE")
DESTRUCTIVE = _annotation("DESTRUCTIVE")


def register_all(server: MCPServer, ctx: ServerContext) -> None:
    from trace_core.mcp.tools import audit, cases, devices, export, system

    system.register(server, ctx)
    cases.register(server, ctx)
    audit.register(server, ctx)
    export.register(server, ctx)
    devices.register(server, ctx)
