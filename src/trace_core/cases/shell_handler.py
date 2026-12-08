from trace_core.cases.service import CaseService
from trace_core.cases.shell_completion import CaseCompletionMixin
from trace_core.cases.shell_imaging import CaseImagingMixin
from trace_core.cases.shell_interactive import CaseInteractiveMixin
from trace_core.core.cli.registry import ShellContext

_ACTION_METHODS = {
    "create": "_interactive_create_case",
    "list": "_interactive_list_cases",
    "cases": "_interactive_list_cases",
    "show": "_interactive_show_case",
    "edit": "_interactive_edit_case",
    "review": "_interactive_review_case",
    "close": "_interactive_close_case",
    "delete": "_interactive_delete_case",
    "restore": "_interactive_restore_case",
    "imaging": "_interactive_list_imaging",
    "imaging-reserve": "_interactive_reserve_imaging",
    "imaging-acquire": "_interactive_acquire_imaging",
    "imaging-abandon": "_interactive_abandon_imaging",
    "select": "_select_case",
    "use": "_select_case",
    "deselect": "_deselect_case",
    "unuse": "_deselect_case",
}


class CaseShellCommandHandler(CaseImagingMixin, CaseInteractiveMixin, CaseCompletionMixin):
    """Case feature handler for the interactive shell REPL."""

    resource = "Case"

    @property
    def command_name(self) -> str:
        return "case"

    @property
    def aliases(self) -> list[str]:
        return [
            "list cases",
            "create case",
            "show case",
            "edit case",
            "review case",
            "close case",
            "delete case",
            "restore case",
            "use case",
            "unuse case",
            "select case",
            "deselect case",
        ]

    def get_help_entries(self) -> list[tuple[str, str, str]]:
        return [
            ("case create", "create case", "Guided interactive wizard to create a new case"),
            ("case list [-s STATUS] [-q QUERY]", "list cases", "List cases (table or --output json)"),
            ("case show [<ID|NUM>]", "show case", "Display case dossier (uses active case if omitted)"),
            ("case select <ID|NUM>", "use case", "Set active case context"),
            ("case deselect", "unuse case", "Clear active case context"),
            ("case edit [<ID|NUM>]", "edit case", "Update case metadata (title, examiner, notes, tags)"),
            ("case review [<ID|NUM>] [--resume]", "review case", "Move under review or return to active work"),
            ("case close [<ID|NUM>]", "close case", "Seal & close (type number to confirm)"),
            ("case delete [<ID|NUM>] [--purge]", "delete case", "Archive (y/N) or purge (type number)"),
            ("case restore [<ID|NUM>]", "restore case", "Restore an archived case"),
            ("case imaging [<ID|NUM>]", "imaging", "List imaging operations for a case"),
            ("case imaging-reserve [<ID|NUM>]", "imaging-reserve", "Reserve an imaging operation"),
            (
                "case imaging-acquire [<ID|NUM>]",
                "imaging-acquire",
                "Acquire a fixture image for the newest reservation (--source PATH)",
            ),
            ("case imaging-abandon <UUID>", "imaging-abandon", "Abandon an unresolved imaging operation"),
            ("ls / sh / ed", "", "Short aliases for list / show / edit"),
        ]

    def execute(self, action: str, args: list[str], ctx: ShellContext) -> bool:
        service: CaseService = ctx.service or CaseService()

        act = action.lower()
        method = _ACTION_METHODS.get(act)
        if method is not None:
            getattr(self, method)(service, args, ctx)
            return True
        return self.unknown_action(
            act, f"Action '{act}' is not valid for case commands. Type 'help' for available actions."
        )
