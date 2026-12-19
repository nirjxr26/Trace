from rich.prompt import Prompt

from trace_core.cases.renderers import render_acquired_image
from trace_core.cases.service import CaseService
from trace_core.cases.shell_shared import _resolve_or_prompt_identifier, print_cancelled
from trace_core.core.cli.args import extract_flag_value, extract_positional
from trace_core.core.cli.error_handler import capture_cli_errors
from trace_core.core.cli.output import parse_output_format
from trace_core.core.cli.registry import ShellContext
from trace_core.core.cli.shell_base import BaseShellHandler
from trace_core.core.errors import ApplicationError
from trace_core.core.ui.renderers import console, prompt_confirm, render_success
from trace_core.core.ui.theme import THEME_TOKENS


class CaseImagingMixin(BaseShellHandler):
    def _interactive_list_imaging(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        from trace_core.imaging.service import ImagingService

        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to list imaging")
        with capture_cli_errors("Imaging Status", exit_on_error=False):
            operations = ImagingService(service.session_manager).list_for_case(ident)
            if parse_output_format(sub_args) == "json":
                import json

                console.print(json.dumps([operation.model_dump(mode="json") for operation in operations], indent=2))
                return
            if not operations:
                console.print("[dim]No imaging operations recorded.[/dim]")
                return
            console.print("\n[bold]IMAGING[/bold]")
            for operation in operations:
                digest = (operation.acquisition_sha256 or "")[:12]
                console.print(f"  {operation.id}  {operation.state.value}  {operation.copied_bytes or '-'}  {digest}")
            console.print("[dim]PREPARING is a reservation, not a completed image.[/dim]\n")

    def _interactive_reserve_imaging(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        from trace_core.imaging.service import ImagingService

        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to reserve imaging")
        if not prompt_confirm(f"Reserve an imaging operation for case '{ident}'?"):
            print_cancelled("Reservation")
            return
        with capture_cli_errors("Imaging Reservation", exit_on_error=False):
            operation = ImagingService(service.session_manager).reserve(ident)
            render_success(f"Imaging reservation {operation.id} created.")
            console.print("[dim]Reservation only; no image acquired.[/dim]")

    def _interactive_acquire_imaging(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        from trace_core.imaging.service import ImagingService

        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to acquire an image")
        source = extract_flag_value(sub_args, "--source") or Prompt.ask(
            f"\n[{THEME_TOKENS['section_title']}]Source path or device node[/{THEME_TOKENS['section_title']}]"
        )
        source = source.strip()
        if not source:
            print_cancelled("Acquisition")
            return
        no_write_blocker = "--no-write-blocker" in sub_args
        if no_write_blocker:
            console.print("[bold red]DIRECT · NOT EVIDENTIARY · Other software may change the drive.[/bold red]")
        with capture_cli_errors("Imaging Acquisition", exit_on_error=False):
            imaging = ImagingService(service.session_manager)
            candidates = imaging.resumable_for_case(ident)
            if not candidates:
                console.print("[dim]No resumable imaging operation for this case.[/dim]")
                return
            selected = extract_flag_value(sub_args, "--operation")
            if not selected and len(candidates) > 1:
                for item in candidates:
                    console.print(
                        f"{item.id}  {item.source_serial or '-'}  {item.copied_bytes or 0} bytes  {item.blocker_mode.value}",
                        markup=False,
                    )
                selected = Prompt.ask("Operation UUID", choices=[str(item.id) for item in candidates])
            if selected:
                candidates = [item for item in candidates if str(item.id) == selected]
                if not candidates:
                    console.print("[dim]No matching resumable operation for this case.[/dim]")
                    return
            operation = imaging.acquire(
                candidates[0].id,
                source,
                fixture_root=extract_flag_value(sub_args, "--fixture-root"),
                allow_real_hardware="--physical" in sub_args,
                allow_software_write_block="--allow-software-write-block" in sub_args,
                attest_hardware_write_block="--hardware-write-block" in sub_args,
                no_write_blocker=no_write_blocker,
            )
            try:
                manifest = imaging.manifest_for(operation.id)
            except ApplicationError:
                manifest = None
            render_acquired_image(operation, manifest)

    def _interactive_abandon_imaging(self, service: CaseService, sub_args: list[str], _ctx: ShellContext) -> None:
        from uuid import UUID

        from trace_core.core.errors import ValidationError
        from trace_core.imaging.service import ImagingService

        positional = extract_positional(sub_args)
        raw = (
            positional[0]
            if positional
            else Prompt.ask(f"\n[{THEME_TOKENS['section_title']}]Operation UUID[/{THEME_TOKENS['section_title']}]")
        )
        try:
            operation_id = UUID(raw.strip())
        except ValueError as exc:
            raise ValidationError("Invalid imaging operation UUID.") from exc
        if not prompt_confirm(f"Abandon imaging operation {operation_id}?"):
            print_cancelled("Abandon")
            return
        with capture_cli_errors("Imaging Abandon", exit_on_error=False):
            ImagingService(service.session_manager).abandon(operation_id)
            render_success("Imaging operation abandoned.")
