"""REPL handler for device commands. Same cores as the Typer app; shell flow only."""

from collections.abc import Callable
from typing import Any

from trace_core.core.cli.shell_base import BaseShellHandler
from trace_core.devices.commands import ACK_FLAGS, PHYSICAL_FLAGS

_ACTIONS = frozenset({"list", "ls", "inspect", "check", "link", "unlink", "history", "export", "help"})
_DEFAULT_HISTORY_LIMIT = 10
_LIST_DEVICES_HELP = "List devices this adapter can see"
_ACTION_HELP = (
    ("list", _LIST_DEVICES_HELP),
    ("ls", _LIST_DEVICES_HELP),
    ("inspect", "Capture the device identity and record it"),
    ("check", "Verify write protection"),
    ("history", "Show prior observations of one device"),
    ("link", "File a device under a case"),
    ("unlink", "Remove a device from a case"),
    ("export", "Write stored observations to a JSONL file"),
    ("help", "Show device help"),
)
# Every value-taking flag across every action. `_first_positional` reads this to avoid
# swallowing the token after one, so it is the union rather than any single action's set.
_VALUE_FLAGS = (
    "--kind",
    "-k",
    "--output",
    "-o",
    "--reason",
    "--case",
    "--limit",
    "-n",
    "--out",
    "--serial",
    "--label",
)
_LIST_FLAGS = ("--kind", "-k", "--output", "-o")
_CHECK_FLAGS = (*PHYSICAL_FLAGS, *ACK_FLAGS, "--output", "-o", "--yes", "-y", "--reason")
_SHOW_FLAGS = (*PHYSICAL_FLAGS, "--output", "-o")
_HISTORY_FLAGS = ("--output", "-o", "--limit", "-n")
_LINK_FLAGS = ("--case", "--label")
_EXPORT_FLAGS = ("--out", "--case", "--serial")


class DeviceShellCommandHandler(BaseShellHandler):
    resource = "Device"

    @property
    def command_name(self) -> str:
        return "device"

    @property
    def aliases(self) -> list[str]:
        return ["devices", "dev"]

    def execute(self, action: str, args: list[str], ctx: object) -> bool:
        from trace_core.core.cli.error_handler import capture_cli_errors
        from trace_core.core.cli.output import parse_output_format

        act = (action or "").lower()
        if act in ("help", "", "?"):
            return self._help()
        if act not in _ACTIONS:
            return self.unknown_action(action, f"Action '{action}' not valid for device. Try `help`.")

        with capture_cli_errors(f"Device {act.title()} Failed", exit_on_error=False):
            return self._dispatch(act, args, parse_output_format)

    def _dispatch(self, act: str, args: list[str], parse_output: Callable[[list[str]], str]) -> bool:
        from trace_core.devices.helpers import do_list
        from trace_core.devices.renderers import render_devices

        output = parse_output(args)
        if act in ("list", "ls"):
            render_devices(do_list(None, _flag(args, "--kind", "-k") or "all", audit_recognition=True), output=output)
            return True
        if act == "export":
            return self._export(args)
        if act == "history":
            return self._history(args, output)

        node = _first_positional(args)
        if node is None:
            self.unknown_action(act, f"device {act} needs a device node. Try `device help`.")
            return False
        if act in ("link", "unlink"):
            return self._link(act, args, node)
        if act == "inspect":
            return self._inspect(args, node, output)
        return self._check(args, node, output)

    def _history(self, args: list[str], output: str) -> bool:
        from trace_core.devices.helpers import do_history
        from trace_core.devices.renderers import render_history

        serial = _first_positional(args)
        if serial is None:
            self.unknown_action("history", "device history needs a device serial. Try `device help`.")
            return False
        render_history(
            do_history(None, serial, _positive_int_or_default(_flag(args, "--limit", "-n"), _DEFAULT_HISTORY_LIMIT)),
            output=output,
        )
        return True

    def _link(self, act: str, args: list[str], node: str) -> bool:
        from trace_core.core.ui.renderers import render_success, sanitize_terminal
        from trace_core.devices.helpers import do_link, do_unlink

        case_number = _flag(args, "--case")
        if not case_number:
            self.unknown_action(act, f"device {act} needs --case CASE_NUMBER.")
            return False
        if act == "link":
            link = do_link(None, node, case_number, label=_flag(args, "--label") or None)
            identity = "" if link.serial else " No observation matched; identity is unverified."
            render_success(f"Filed {sanitize_terminal(link.node)} under {link.case_number}.{identity}")
        else:
            do_unlink(None, node, case_number)
            render_success(f"Removed {sanitize_terminal(node)} from {case_number}.")
        return True

    def _inspect(self, args: list[str], node: str, output: str) -> bool:
        from trace_core.devices.helpers import do_inspect, do_node_case_numbers
        from trace_core.devices.renderers import render_inspection

        real = any(flag in args for flag in PHYSICAL_FLAGS)
        render_inspection(
            do_inspect(None, node, allow_real_hardware=real),
            output=output,
            case_numbers=do_node_case_numbers(None, node),
        )
        return True

    def _check(self, args: list[str], node: str, output: str) -> bool:
        from trace_core.devices.commands import require_override_confirmation
        from trace_core.devices.helpers import do_check
        from trace_core.devices.renderers import render_gate

        real = any(flag in args for flag in PHYSICAL_FLAGS)
        acknowledged = any(flag in args for flag in ACK_FLAGS)
        assume_yes = "--yes" in args or "-y" in args
        if require_override_confirmation(acknowledged, assume_yes):
            render_gate(
                do_check(
                    None,
                    node,
                    allow_real_hardware=real,
                    acknowledge_unverified_source=acknowledged,
                    override_reason=_flag(args, "--reason") or "",
                ),
                output=output,
            )
        return True

    def _export(self, args: list[str]) -> bool:
        from trace_core.core.ui.renderers import render_success
        from trace_core.devices.helpers import do_export

        out = _flag(args, "--out")
        if not out:
            self.unknown_action("export", "device export needs --out <file>. Try `device help`.")
            return False
        path = do_export(out, case_number=_flag(args, "--case") or None, serial=_flag(args, "--serial") or None)
        render_success(f"Wrote device observations to {path}.")
        return True

    def _help(self) -> bool:
        from trace_core.core.ui.renderers import console

        for usage, _, desc in self.get_help_entries():
            console.print(f"[dim]{usage}[/dim] - {desc}")
        return True

    def get_completions(self, text: str, ctx: object) -> list[Any]:
        """`(value, description)` pairs, matching the case handler's contract.

        Values carry no trailing space: the shell completer appends it, so a value that
        arrives pre-spaced is offered twice under the same prefix. The shell asks every
        handler for every line, so a handler that does not recognise the leading word must
        answer nothing or it will offer its actions under another command.
        """
        _ = ctx
        parts = text.split()
        if not self.owns_text(text):
            return []
        if len(parts) < 2 or (len(parts) == 2 and not text.endswith(" ")):
            prefix = "" if text.endswith(" ") else parts[-1].lower()
            return [(action, description) for action, description in _ACTION_HELP if action.startswith(prefix)]
        current = "" if text.endswith(" ") else parts[-1]
        if parts[1].lower() in ("check", "inspect") and not current.startswith("-"):
            return _complete_nodes(current)
        if parts[1].lower() == "history" and not current.startswith("-"):
            return _complete_serials(current)
        return [(flag, "") for flag in _flags_for(parts[1].lower()) if flag.startswith(current)]

    def get_help_entries(self) -> list[tuple[str, str, str]]:
        return [
            ("device list", "", _LIST_DEVICES_HELP),
            ("device list --kind os", "", "List only real-hardware nodes"),
            ("device inspect <node>", "", "Capture the device identity and record it"),
            ("device inspect <node> --case <case>", "", "File the observation under a case"),
            ("device check <node>", "", "Verify write protection; aborts when writable"),
            ("device check --ack-unverified <node>", "", "Proceed past UNKNOWN (records an override)"),
            ("device history <serial>", "", "Prior observations of one device, newest first"),
            ("device export --out <file>", "", "Write observations to a JSONL file"),
            ("device export --out <f> --case <c>", "", "Only that case's devices"),
            ("device link <node> --case <case>", "", "File a device under a case"),
            ("device unlink <node> --case <case>", "", "Remove a device from a case"),
        ]


def _flags_for(action: str) -> tuple[str, ...]:
    if action in ("list", "ls"):
        return _LIST_FLAGS
    if action == "check":
        return _CHECK_FLAGS
    if action == "history":
        return _HISTORY_FLAGS
    if action == "export":
        return _EXPORT_FLAGS
    if action in ("link", "unlink"):
        return _LINK_FLAGS
    return _SHOW_FLAGS


def _complete_nodes(prefix: str) -> list[tuple[str, str]]:
    """Enumerated nodes plus their short ids. Completion never fails the line."""
    from sqlalchemy.exc import SQLAlchemyError

    from trace_core.core.errors import ApplicationError
    from trace_core.devices._subprocess import HelperFailure
    from trace_core.devices.helpers import do_list
    from trace_core.devices.service import short_id

    try:
        devices = do_list(None, "all")
    except (ApplicationError, HelperFailure, SQLAlchemyError):
        return []
    lowered = prefix.lower()
    found: list[tuple[str, str]] = []
    for device in devices:
        meta = device.model_hint or ""
        if device.node.lower().startswith(lowered):
            found.append((device.node, meta))
        alias = short_id(device.node)
        if alias != device.node and alias.lower().startswith(lowered):
            found.append((alias, meta))
    return found


def _positive_int_or_default(raw: str | None, default: int) -> int:
    """A limit must be a positive whole number. Bad input falls back rather than raising."""
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _complete_serials(prefix: str) -> list[tuple[str, str]]:
    """Serials of devices that have been observed, so `history` takes a real argument."""
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from trace_core.core.database.session import db_manager
    from trace_core.devices.models import DeviceFingerprintModel

    try:
        with db_manager.session() as session:
            serials = session.scalars(
                select(DeviceFingerprintModel.serial).distinct().order_by(DeviceFingerprintModel.serial)
            ).all()
    except SQLAlchemyError:
        return []
    lowered = prefix.lower()
    return [(serial, "observed device") for serial in serials if serial.lower().startswith(lowered)]


def _flag(args: list[str], *names: str) -> str | None:
    wanted = set(names)
    for index, token in enumerate(args):
        name, separator, value = token.partition("=")
        if name not in wanted:
            continue
        if separator:
            return value
        if index + 1 < len(args):
            return args[index + 1]
    return None


def _first_positional(args: list[str]) -> str | None:
    """The node, skipping values consumed by value-taking flags.

    Boolean flags must not swallow the token after them: treating `--allow-real-hardware`
    as value-taking made `device check --allow-real-hardware /dev/sda` report a missing node.
    """
    skip = False
    for token in args:
        if skip:
            skip = False
            continue
        if token.startswith("-"):
            if token in _VALUE_FLAGS or any(token.startswith(f"{name}=") for name in _VALUE_FLAGS):
                skip = "=" not in token
            continue
        return token
    return None
