from trace_core.core.cli.shell_base import BaseShellHandler


class UpdateShellCommandHandler(BaseShellHandler):
    resource = "Update"

    @property
    def command_name(self) -> str:
        return "update"

    def execute(self, action: str, args: list[str], ctx: object) -> bool:
        from trace_core.core.cli.error_handler import capture_cli_errors

        act = (action or "").lower()
        if act in ("", "help"):
            from trace_core.core.ui.renderers import console

            for usage, _, desc in self.get_help_entries():
                console.print(f"[dim]{usage}[/dim] — {desc}")
            return True
        if act == "check":
            return self._shell_check()
        if act == "install":
            from trace_core.core.ui.renderers import console

            with capture_cli_errors("Update Install", exit_on_error=False):
                console.print("[yellow]Use standalone CLI for installs: trace update install --yes[/yellow]")
            return True
        return self.unknown_action(
            act, f"Action '{act}' is not valid for update commands. Type 'help' for available actions."
        )

    def _shell_check(self) -> bool:
        from trace_core.core.cli.error_handler import capture_cli_errors
        from trace_core.updates.checker import cached_check, resolve_channel, resolve_manifest_target
        from trace_core.updates.renderers import render_shell_check_card

        with capture_cli_errors("Update Check", exit_on_error=False):
            channel = resolve_channel(None)
            target = resolve_manifest_target(None)
            render_shell_check_card(cached_check(target, channel), channel)
        return True

    def _action_flags(self, action: str) -> list[str]:
        from typer.main import get_command

        from trace_core.updates.commands import update_app

        group = get_command(update_app)
        command = getattr(group, "commands", {}).get(action)
        if command is None:
            return []
        return [opt for param in command.params for opt in getattr(param, "opts", ())]

    def get_completions(self, text: str, ctx: object) -> list[str]:
        """Flag completions shared with case handler pattern. No new completer framework."""
        _ = ctx
        if not self.owns_text(text):
            return []
        actions = [("check", "Check for updates"), ("install", "Install update")]
        parts = text.split()
        curr = parts[-1] if parts and not text.endswith(" ") else ""
        if len(parts) == 1 and text.endswith(" "):
            return [a for a, _ in actions]
        if len(parts) >= 2 and parts[0] == "update":
            action = parts[1]
            if len(parts) == 2 and not text.endswith(" "):
                return [a for a, _ in actions if a.startswith(action)]
            return [f for f in self._action_flags(action) if f.startswith(curr)]
        return []

    def get_help_entries(self) -> list[tuple[str, str, str]]:
        # Syntaxes must fit the shared 36-col help grid (see _print_help_row);
        # remaining flags stay discoverable via tab-completion and --help.
        return [
            ("update check", "", "Check for available update"),
            ("update install (via CLI only)", "", "Install requires standalone CLI with --yes"),
        ]
