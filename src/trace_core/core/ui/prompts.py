from rich.prompt import Confirm, Prompt
from rich.text import Text

from trace_core.core.ui.layout import KV_WIDTH_DEFAULT, breakpoint_width, fit_text
from trace_core.core.ui.terminal import console
from trace_core.core.ui.theme import THEME_TOKENS


def _prompt_label(label: str) -> str:
    return f"  [{THEME_TOKENS['label']}]{label.strip():<{KV_WIDTH_DEFAULT}}[/{THEME_TOKENS['label']}]"


def prompt_required(label: str, error_msg: str) -> str:
    """Prompt for a required non-empty string input."""
    val = ""
    while not val:
        val = Prompt.ask(_prompt_label(label)).strip()
        if not val:
            console.print(f"    [{THEME_TOKENS['danger']}][!] {error_msg}[/{THEME_TOKENS['danger']}]")
    return val


def prompt_optional(label: str, hint: str = "optional", default: str = "") -> str:
    """Prompt for an optional string input."""
    hint_str = f"({hint})" if hint else ""
    return Prompt.ask(
        _prompt_label(label) + f"[{THEME_TOKENS['muted']}]{hint_str}[/{THEME_TOKENS['muted']}]",
        default=default,
    )


def prompt_confirm(message: str, is_danger: bool = False, default: bool = False) -> bool:
    """Display themed confirmation prompt."""
    color = THEME_TOKENS["danger"] if is_danger else THEME_TOKENS["warning"]
    return Confirm.ask(f"  [{color}]{message}[/{color}]", default=default)


def confirm_typed_number(identifier: str, action: str) -> bool:
    """Destructive-action guard: the operator types the identifier back.

    Single source for the CLI close/purge confirmations and the shell's variant,
    which each carried their own prompt wording and cancel message.
    """
    from rich.prompt import Prompt

    typed = Prompt.ask(f"  Type '{identifier}' to confirm {action}")
    if typed.strip() != identifier.strip():
        console.print(f"[dim]{action.capitalize()} cancelled (mismatch).[/dim]")
        return False
    return True


def render_wizard_header(title: str, note: str = "fields marked * are required") -> None:
    """Render standardized wizard initiation header."""
    bp, term_w = breakpoint_width()
    console.print("")
    header = Text()
    header.append(f"  {fit_text(title, max(20, term_w - 6))}", style=THEME_TOKENS["accent"])
    if bp == "XS":
        header.append("\n", style=THEME_TOKENS["muted"])
        header.append(f"  {fit_text(note, max(20, term_w - 4))}\n", style=THEME_TOKENS["muted"])
    else:
        header.append(f" — {note}\n", style=THEME_TOKENS["muted"])
    console.print(header)
