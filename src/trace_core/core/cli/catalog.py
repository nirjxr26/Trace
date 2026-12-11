"""Single source for feature registration shared by Typer main and REPL shell."""

from typing import Any


def _features() -> list[tuple[str, Any, Any]]:
    """(name, Typer sub-app, REPL handler) in registration order."""
    from trace_core.audit.commands import audit_app
    from trace_core.audit.shell_handler import AuditShellCommandHandler
    from trace_core.cases.commands import case_app
    from trace_core.cases.shell_handler import CaseShellCommandHandler
    from trace_core.cli.export_commands import export_app
    from trace_core.core.cli.db_commands import db_app
    from trace_core.core.cli.uninstall_handler import UninstallShellCommandHandler
    from trace_core.devices.commands import device_app
    from trace_core.devices.shell_handler import DeviceShellCommandHandler
    from trace_core.mcp.commands import mcp_app
    from trace_core.updates.commands import update_app
    from trace_core.updates.shell_handler import UpdateShellCommandHandler

    return [
        ("case", case_app, CaseShellCommandHandler()),
        ("device", device_app, DeviceShellCommandHandler()),
        ("audit", audit_app, AuditShellCommandHandler()),
        ("db", db_app, None),
        ("update", update_app, UpdateShellCommandHandler()),
        ("mcp", mcp_app, None),
        ("export", export_app, None),
        ("uninstall", None, UninstallShellCommandHandler()),
    ]


def feature_apps() -> list[tuple[str, Any]]:
    """Typer sub-apps in registration order. Same list for main.py."""
    return [(name, app) for name, app, _ in _features() if app is not None]


def default_handlers() -> list[Any]:
    """REPL handlers in registration order. Same set for shell.py.

    A failing import propagates. These modules have no optional runtime dependency, so
    swallowing it only removed a whole command group from the shell with no diagnostic,
    which is the one failure mode a forensic tool must not have.
    """
    return [handler for _, _, handler in _features() if handler is not None]
