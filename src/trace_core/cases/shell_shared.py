from rich.prompt import Prompt

from trace_core.core.cli.args import extract_positional
from trace_core.core.cli.registry import ShellContext
from trace_core.core.ui.renderers import console
from trace_core.core.ui.theme import THEME_TOKENS

CASE_ACTIONS = [
    ("create", "Guided case wizard"),
    ("list", "List all cases"),
    ("show", "Display case dossier"),
    ("edit", "Update case metadata"),
    ("review", "Move under review or return to active work"),
    ("close", "Seal & close case"),
    ("delete", "Archive or purge case"),
    ("restore", "Restore archived case"),
    ("select", "Set active case context"),
    ("deselect", "Clear active case context"),
    ("imaging", "List imaging operations"),
    ("imaging-reserve", "Reserve an imaging operation"),
    ("imaging-acquire", "Acquire a fixture file or physical device (--physical, --no-write-blocker)"),
    ("imaging-abandon", "Abandon an unresolved operation"),
]

CASE_FLAGS = [
    ("--status", "Filter by case status"),
    ("--search", "Search title/examiner/notes"),
    ("--output", "table|json"),
    ("--all", "Include deleted cases"),
    ("--limit", "Max rows"),
    ("--offset", "Skip rows"),
    ("--recent", "5 most recently updated"),
    ("-s", "Filter by status"),
    ("-q", "Search query"),
    ("-o", "table|json"),
    ("-a", "Include deleted cases"),
]

RESUME_LABEL = "Return to active work"

STATUS_CHOICES = [
    ("OPEN", "Active case"),
    ("UNDER_REVIEW", "Case under review"),
    ("CLOSED", "Sealed closed case"),
    ("ARCHIVED", "Archived / soft-deleted"),
    ("ALL", "All statuses"),
]

FORMAT_CHOICES = [("table", "Formatted table view"), ("json", "Raw JSON export")]

_CASE_VALUE_FLAGS = (
    "--status",
    "-s",
    "--search",
    "-q",
    "--output",
    "-o",
    "--limit",
    "--offset",
    "--reason",
    "-r",
    "--title",
    "-t",
    "--examiner",
    "-e",
    "--desc",
    "--notes",
    "--tags",
    "--source",
    "--fixture-root",
)


def print_cancelled(action: str) -> None:
    console.print(f"\n[dim]{action} cancelled.[/dim]\n")


def _resolve_target_identifier(sub_args: list[str], ctx: ShellContext) -> str | None:
    positional = extract_positional(sub_args, *_CASE_VALUE_FLAGS)
    if positional:
        return positional[0]
    if ctx.active_case:
        return ctx.active_case.number
    return None


def _resolve_or_prompt_identifier(sub_args: list[str], ctx: ShellContext, action_label: str = "") -> str:
    ident = _resolve_target_identifier(sub_args, ctx)
    if not ident:
        prompt_text = f"Enter Case Number or UUID {action_label}".strip()
        ident = Prompt.ask(f"\n[{THEME_TOKENS['section_title']}]{prompt_text}[/{THEME_TOKENS['section_title']}]")
    return ident.strip()
