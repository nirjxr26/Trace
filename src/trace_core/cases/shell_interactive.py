from typing import Any

from rich.markup import escape
from rich.prompt import Prompt

from trace_core.cases.domain import parse_status_value
from trace_core.cases.dto import (
    CaseCreateDto,
    CaseFilterDto,
    CaseResponseDto,
    CaseUpdateDto,
    archived_scope,
    parse_tags,
)
from trace_core.cases.renderers import render_case, render_case_detail, render_cases
from trace_core.cases.service import CaseService
from trace_core.cases.shell_shared import RESUME_LABEL, _resolve_or_prompt_identifier, print_cancelled
from trace_core.core.cli.args import extract_flag_value, extract_int_flag, has_flag
from trace_core.core.cli.error_handler import capture_cli_errors
from trace_core.core.cli.output import parse_output_format
from trace_core.core.cli.registry import ShellContext
from trace_core.core.cli.shell_base import BaseShellHandler
from trace_core.core.ui.renderers import (
    console,
    get_warning_icon,
    prompt_confirm,
    prompt_optional,
    prompt_required,
    render_success,
    render_wizard_header,
)
from trace_core.core.ui.theme import THEME_TOKENS


def _sync_active_case(ctx: ShellContext, case: Any) -> None:
    """Refresh shell active-case snapshot when the underlying case changed."""
    if ctx.active_case and ctx.active_case.id == case.id:
        ctx.active_case = case


def _clear_active_if_matches(ctx: ShellContext, case_id: Any) -> None:
    """Clear shell active-case context when its case was archived/purged."""
    if ctx.active_case and ctx.active_case.id == case_id:
        ctx.active_case = None


def _parse_list_options(sub_args: list[str]) -> tuple[CaseFilterDto, str]:
    raw_status = extract_flag_value(sub_args, "--status", "-s")
    status = parse_status_value(raw_status)
    search = extract_flag_value(sub_args, "--search", "-q")
    output = parse_output_format(sub_args)
    include_deleted, deleted_only = archived_scope(raw_status, has_flag(sub_args, "--all", "-a"))
    filter_dto = CaseFilterDto(
        status=status,
        search=search,
        include_deleted=include_deleted,
        deleted_only=deleted_only,
        limit=extract_int_flag(sub_args, 50, "--limit"),
        offset=extract_int_flag(sub_args, 0, "--offset"),
    )
    if has_flag(sub_args, "--recent"):
        filter_dto = filter_dto.with_recent()
    return filter_dto, output


class CaseInteractiveMixin(BaseShellHandler):
    def _deselect_case(self, _service: CaseService, _sub_args: list[str], ctx: ShellContext) -> None:
        ctx.active_case = None
        console.print("[dim]Active case context cleared.[/dim]")

    def _interactive_create_case(self, service: CaseService, _sub_args: list[str], ctx: ShellContext) -> None:
        render_wizard_header("New Case", "fields marked * are required")

        title = prompt_required("* Title", "Case title cannot be empty.")
        examiner = prompt_required("* Lead Examiner", "Lead examiner cannot be empty.")

        number = prompt_optional("Case Number", hint="auto-generated if left blank")
        description = prompt_optional("Description", hint="optional")
        # tag autosuggest from existing taxonomy
        try:
            existing = sorted({t for c in service.list_cases() for t in c.tags})[:10]
            if existing:
                console.print(f"  [dim]Existing tags: {escape(', '.join(existing))}[/dim]")
        except Exception as exc:
            import structlog

            structlog.get_logger().debug("existing tag autosuggest failed", error=str(exc))
        tags_raw = prompt_optional("Tags", hint="comma-separated, optional")

        tags = parse_tags(tags_raw) or []

        dto = CaseCreateDto(
            title=title,
            lead_examiner=examiner,
            number=number.strip() if number.strip() else None,
            description=description.strip() if description.strip() else None,
            tags=tags,
        )

        with capture_cli_errors(
            "Duplicate Case Number",
            exit_on_error=False,
            default_remediation="Choose a unique case number or leave empty to auto-generate.",
        ):
            created = service.create_case(dto)
            ctx.active_case = created
            render_success(f"Case '{created.number}' created and set as active.")
            render_case_detail(created)

    def _interactive_list_cases(
        self, service: CaseService, sub_args: list[str], ctx: ShellContext | None = None
    ) -> None:
        with capture_cli_errors("Query Failed", exit_on_error=False):
            filter_dto, output_format = _parse_list_options(sub_args)
            cases = service.list_cases(filter_dto)
            active_case = ctx.active_case if ctx else None
            render_cases(cases, output_format, active_number=active_case.number if active_case else None)

    def _interactive_show_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        output_format = parse_output_format(sub_args)
        ident = _resolve_or_prompt_identifier(sub_args, ctx)

        with capture_cli_errors(
            "Show Case", exit_on_error=False, default_remediation="Use `case list` to inspect available cases."
        ):
            from trace_core.audit.helpers import fetch_case_with_history
            from trace_core.devices.helpers import do_case_device_rows

            case, events = fetch_case_with_history(service, ident)
            render_case(case, output_format, events, do_case_device_rows(service.session_manager, case.number))

    def _collect_edit_values(self, case: CaseResponseDto) -> tuple[dict[str, Any], str]:
        console.print(
            f"\n[{THEME_TOKENS['section_title']}]Editing Case '{case.number}'[/{THEME_TOKENS['section_title']}] [{THEME_TOKENS['muted']}](press Enter to keep current value):[/{THEME_TOKENS['muted']}]\n"
        )
        new_title = Prompt.ask(f"  [{THEME_TOKENS['label']}]Title[/{THEME_TOKENS['label']}]", default=case.title)
        new_examiner = Prompt.ask(
            f"  [{THEME_TOKENS['label']}]Lead Examiner[/{THEME_TOKENS['label']}]", default=case.lead_examiner
        )
        new_desc = Prompt.ask(
            f"  [{THEME_TOKENS['label']}]Description[/{THEME_TOKENS['label']}]", default=case.description or ""
        )
        new_notes = Prompt.ask(
            f"  [{THEME_TOKENS['label']}]Investigation Notes[/{THEME_TOKENS['label']}]", default=case.notes or ""
        )
        new_tags = Prompt.ask(
            f"  [{THEME_TOKENS['label']}]Tags (comma-separated)[/{THEME_TOKENS['label']}]",
            default=", ".join(case.tags) if case.tags else "",
        )
        reason = prompt_optional("Reason", hint="why, optional")

        # Clear rules: required fields keep current on blank; optionals clear to "".
        # (The service treats None and "" as the same empty and stores None,
        # so the preview normalizes identically to stay in agreement with it.)
        values = {
            "title": new_title.strip() or case.title,
            "lead_examiner": new_examiner.strip() or case.lead_examiner,
            "description": new_desc.strip(),
            "notes": new_notes.strip(),
            "tags": parse_tags(new_tags) or [],
        }
        return values, reason

    def _confirm_edit_changes(self, before: dict[str, Any], after: dict[str, Any]) -> bool | None:
        from trace_core.audit.renderers import format_change_value
        from trace_core.cases.domain import changed_fields

        changed = changed_fields(before, after)
        if not changed:
            console.print("\n[dim]No changes detected.[/dim]\n")
            return None
        console.print(f"\n[{THEME_TOKENS['accent']}]Changes:[/{THEME_TOKENS['accent']}]")
        for k in changed:
            console.print(f'  {k}: "{format_change_value(before[k])}" → "{format_change_value(after[k])}"')
        return prompt_confirm("Apply these changes?")

    def _interactive_edit_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to edit")

        with capture_cli_errors("Update Case", exit_on_error=False):
            case = service.get_case(ident)
            after_vals, reason = self._collect_edit_values(case)

            from trace_core.cases.domain import normalise_optional, tracked_snapshot

            before = tracked_snapshot(case)
            # Same empty-normalization as the service (None == ""), so legacy ""
            # rows don't preview a change the service will skip.
            before = {
                **before,
                "description": normalise_optional(before["description"]),
                "notes": normalise_optional(before["notes"]),
            }
            preview = {
                **after_vals,
                "description": normalise_optional(after_vals["description"]),
                "notes": normalise_optional(after_vals["notes"]),
            }

            decision = self._confirm_edit_changes(before, preview)
            if decision is None:
                return
            if not decision:
                print_cancelled("Edit")
                return

            dto = CaseUpdateDto(
                title=after_vals["title"],
                lead_examiner=after_vals["lead_examiner"],
                description=after_vals["description"],
                notes=after_vals["notes"],
                tags=after_vals["tags"],
            )
            updated = service.update_case(ident, dto, reason=reason)
            _sync_active_case(ctx, updated)
            render_success(f"Case '{updated.number}' updated.")
            render_case_detail(updated)

    def _confirm_typed(self, ident: str, action: str) -> bool:
        from trace_core.core.ui.renderers import confirm_typed_number

        if not confirm_typed_number(ident, action):
            console.print("")
            return False
        return True

    def _interactive_review_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        resume = has_flag(sub_args, "--resume")
        ident_args = [a for a in sub_args if a != "--resume"]
        ident = _resolve_or_prompt_identifier(ident_args, ctx, "to review")

        console.print("")
        verb = RESUME_LABEL if resume else "Move under review"
        if not prompt_confirm(f"{verb}: case '{ident}'?"):
            print_cancelled("Review")
            return

        with capture_cli_errors("Review Case", exit_on_error=False):
            updated = service.review_case(ident, resume=resume)
            _sync_active_case(ctx, updated)
            message = (
                f"Case '{updated.number}' returned to active work."
                if resume
                else f"Case '{updated.number}' moved under review."
            )
            render_success(message)
            render_case_detail(updated)

    def _interactive_close_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to close")

        console.print("")
        if not self._confirm_typed(ident, "close"):
            return

        reason = prompt_required("Reason", "A closure reason is required to seal a case.")
        closed_by = prompt_optional("Closed By", hint="examiner name, optional")
        with capture_cli_errors("Close Case", exit_on_error=False):
            from trace_core.audit.anchor import describe_anchor

            closed = service.close_case(ident, reason=reason, closed_by=closed_by)
            _sync_active_case(ctx, closed)
            render_success(f"Case '{closed.number}' closed permanently.")
            line = describe_anchor(service.session_manager, closed.number)
            if line is not None:
                console.print(f"[dim]{escape(line)}[/dim]")
            render_case_detail(closed)

    def _interactive_delete_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        purge = has_flag(sub_args, "--purge")
        ident_args = [a for a in sub_args if a != "--purge"]
        ident = _resolve_or_prompt_identifier(ident_args, ctx, "to delete")

        console.print("")
        if purge:
            warn_icon = get_warning_icon()
            console.print(f"  [{THEME_TOKENS['danger']}]{warn_icon} Purge is irreversible![/{THEME_TOKENS['danger']}]")
            if not self._confirm_typed(ident, "purge"):
                return
        else:
            prompt_msg = f"Archive case '{ident}'?"
            if not prompt_confirm(prompt_msg, is_danger=False):
                print_cancelled("Archive")
                return

        with capture_cli_errors("Delete Case", exit_on_error=False):
            target = service.get_case(ident)
            service.delete_case(ident, purge=purge)
            _clear_active_if_matches(ctx, target.id)
            render_success(f"Case '{ident}' purged permanently." if purge else f"Case '{ident}' archived.")

    def _interactive_restore_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to restore")

        console.print("")
        if not prompt_confirm(f"Restore archived case '{ident}'?"):
            print_cancelled("Restore")
            return

        with capture_cli_errors("Restore Case", exit_on_error=False):
            restored = service.restore_case(ident)
            _sync_active_case(ctx, restored)
            render_success(f"Case '{ident}' restored.")

    def _select_case(self, service: CaseService, sub_args: list[str], ctx: ShellContext) -> None:
        ident = _resolve_or_prompt_identifier(sub_args, ctx, "to select")

        with capture_cli_errors("Select Case", exit_on_error=False):
            case = service.get_case(ident)
            ctx.active_case = case
            render_success(f"Active case set to '{case.number}' ({case.title}).")
