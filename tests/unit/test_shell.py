"""Unit tests for interactive console shell dispatching."""

import pytest

from tests.helpers import TickClock
from trace_core.cases.dto import CaseCreateDto
from trace_core.cases.service import CaseService
from trace_core.cli.shell import InteractiveShell
from trace_core.core.database.session import DatabaseSessionManager

pytestmark = pytest.mark.unit


def test_shell_line_execution_and_aliases(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    shell = InteractiveShell()
    shell.service = service

    # Prepopulate a case
    service.create_case(
        CaseCreateDto(
            number="2026-SH-0001",
            title="Shell Test Case",
            lead_examiner="Investigator Shell",
        )
    )

    # Test 'list cases' natural alias
    shell.execute_line("list cases")
    assert "2026-SH-0001" in capsys.readouterr().out

    # Test 'case select' context setting
    shell.execute_line("case select 2026-SH-0001")
    assert shell.active_case is not None
    assert shell.active_case.number == "2026-SH-0001"
    assert shell.get_prompt_text() == "trace [2026-SH-0001]> "

    # Test 'show case' with active case context
    shell.execute_line("show case")
    assert "Shell Test Case" in capsys.readouterr().out

    # Test 'status' command
    shell.execute_line("status")
    assert "Active Case" in capsys.readouterr().out

    # Test 'case list --output json'
    shell.execute_line("case list --output json")
    listed = json.loads(capsys.readouterr().out)
    assert [row["number"] for row in listed] == ["2026-SH-0001"]

    # Test 'case show 2026-SH-0001 --output json'
    shell.execute_line("case show 2026-SH-0001 --output json")
    shown = json.loads(capsys.readouterr().out)
    assert shown["number"] == "2026-SH-0001"

    # Test 'case deselect'
    shell.execute_line("case deselect")
    assert shell.active_case is None
    assert shell.get_prompt_text() == "trace> "


def test_shell_autocompletion_and_suggestions(service: CaseService) -> None:
    from prompt_toolkit.document import Document

    shell = InteractiveShell(service=service)
    service.create_case(
        CaseCreateDto(
            number="2026-SH-0002",
            title="Auto Suggestion Test",
            lead_examiner="Investigator Suggest",
        )
    )

    # 1. Root command completion
    doc_root = Document("c")
    completions = [c.text for c in shell.completer.get_completions(doc_root, None)]
    assert "case" in completions
    assert "clear" in completions

    # 2. Subcommand completion for "case "
    doc_sub = Document("case ")
    sub_completions = [c.text for c in shell.completer.get_completions(doc_sub, None)]
    assert "create" in sub_completions
    assert "list" in sub_completions
    assert "show" in sub_completions

    # 3. Specific prefix completion for "case l"
    doc_prefix = Document("case l")
    prefix_completions = [c.text for c in shell.completer.get_completions(doc_prefix, None)]
    assert prefix_completions == ["list"]

    # 4. Flag completion for "case list "
    doc_flags = Document("case list ")
    flag_completions = [c.text for c in shell.completer.get_completions(doc_flags, None)]
    assert "--status" in flag_completions
    assert "--search" in flag_completions

    # 5. Status enum values
    doc_status = Document("case list --status ")
    status_completions = [c.text for c in shell.completer.get_completions(doc_status, None)]
    assert "OPEN" in status_completions
    assert "CLOSED" in status_completions

    # 6. Candidate case number completion
    doc_show = Document("case show ")
    case_completions = [c.text for c in shell.completer.get_completions(doc_show, None)]
    assert "2026-SH-0002" in case_completions

    # 7. AutoSuggest
    from trace_core.cli.shell import TraceAutoSuggest

    suggester = TraceAutoSuggest(shell)
    sug_c = suggester.get_suggestion(None, Document("c"))
    assert sug_c is not None
    assert sug_c.text == "ase list"

    sug_case = suggester.get_suggestion(None, Document("case "))
    assert sug_case is not None
    assert sug_case.text == "list"


def test_shell_completion_bootstraps_service_before_first_command(
    service: CaseService, session_manager: DatabaseSessionManager
) -> None:
    from prompt_toolkit.document import Document

    service.create_case(
        CaseCreateDto(
            number="2026-SH-0003",
            title="Completion Before First Command",
            lead_examiner="Investigator Suggest",
        )
    )

    shell = InteractiveShell(session_manager=session_manager)
    assert shell.service is None

    doc_show = Document("case show ")
    completions = [c.text for c in shell.completer.get_completions(doc_show, None)]

    assert "2026-SH-0003" in completions


def test_shell_rejects_invalid_status_like_typer(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify shell surfaces invalid --status instead of silently unfiltering."""
    from trace_core.cli.shell import InteractiveShell

    shell = InteractiveShell()
    shell.service = service
    shell.execute_line("case list --status BOGUS")
    assert "not valid" in capsys.readouterr().out


def test_shell_flag_values_are_not_identifiers(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify `case show --output json` resolves the active case, not 'json'."""
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cli.shell import InteractiveShell

    service.create_case(CaseCreateDto(number="2026-FLAG-0001", title="Flag Value", lead_examiner="Ex"))
    shell = InteractiveShell()
    shell.service = service
    shell.execute_line("case select 2026-FLAG-0001")
    capsys.readouterr()
    shell.execute_line("case show --output json")
    assert "2026-FLAG-0001" in capsys.readouterr().out


def test_shell_audit_positional_case(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify `audit show <number>` scopes to that case without --case."""
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cli.shell import InteractiveShell

    service.create_case(CaseCreateDto(number="2026-POS-0001", title="Positional", lead_examiner="Ex"))
    shell = InteractiveShell()
    shell.service = service
    shell.execute_line("audit show 2026-POS-0001")
    assert "2026-POS-0001" in capsys.readouterr().out


def test_shell_audit_filters_by_device(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    from trace_core.audit.domain import AuditAction
    from trace_core.audit.repository import SqlAlchemyAuditRepository
    from trace_core.cli.shell import InteractiveShell

    with service.session_manager.session() as session:
        repo = SqlAlchemyAuditRepository(session)
        repo.append(
            AuditAction.DEVICE_INSPECTED, "Ex", None, None, {}, subject_type="device", subject_device_serial="SYNTH-9"
        )
        repo.append(
            AuditAction.DEVICE_INSPECTED, "Ex", None, None, {}, subject_type="device", subject_device_serial="SYNTH-1"
        )
        session.commit()
    shell = InteractiveShell()
    shell.service = service
    shell.execute_line("audit show --device SYNTH-9 --output json")
    out = capsys.readouterr().out
    assert "SYNTH-9" in out
    assert "SYNTH-1" not in out


def test_shell_case_show_lists_linked_devices(device_file_env, capsys) -> None:  # type: ignore[no-untyped-def]
    from typer.testing import CliRunner

    from trace_core.cases.shell_handler import CaseShellCommandHandler
    from trace_core.cli.main import app
    from trace_core.core.cli.registry import ShellContext

    number = "2026-SHC-0001"
    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["case", "create", "--number", number, "--title", "Shell Link", "--examiner", "Ex"]
        ).exit_code
        == 0
    )
    disk_a = str(device_file_env / "disk-a.dd")
    assert runner.invoke(app, ["device", "link", disk_a, "--case", number, "--label", "bag-9"]).exit_code == 0
    assert CaseShellCommandHandler().execute("show", [number], ShellContext()) is True
    out = capsys.readouterr().out
    assert "LINKED DEVICE" in out
    assert "bag-9" in out
    assert "disk-a.dd" in "".join(out.splitlines())
    assert runner.invoke(app, ["device", "unlink", disk_a, "--case", number]).exit_code == 0


def test_shell_edit_clear_rules(service: CaseService, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify blank required fields keep values while blank optionals clear."""
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cli.shell import InteractiveShell

    service.create_case(
        CaseCreateDto(
            number="2026-CLR-0001",
            title="Keep Me",
            lead_examiner="Keep Ex",
            description="Drop Me",
            notes="Drop Notes",
            tags=["a"],
        )
    )
    shell = InteractiveShell()
    shell.service = service
    answers = iter(["   ", "   ", "", "", "", ""])
    monkeypatch.setattr("trace_core.cases.shell_interactive.Prompt.ask", lambda *a, **k: next(answers))
    monkeypatch.setattr("trace_core.cases.shell_interactive.prompt_optional", lambda *a, **k: "")
    monkeypatch.setattr("trace_core.cases.shell_interactive.prompt_confirm", lambda *a, **k: True)
    shell.execute_line("case edit 2026-CLR-0001")

    updated = service.get_case("2026-CLR-0001")
    assert updated.title == "Keep Me"
    assert updated.lead_examiner == "Keep Ex"
    # Cleared optionals canonicalize to None (None == "" to the service).
    assert updated.description is None
    assert updated.notes is None
    assert updated.tags == []


def test_shell_imaging_reserves_acquires_and_abandons(
    service: CaseService,
    temp_storage,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    from trace_core.cases.shell_handler import CaseShellCommandHandler
    from trace_core.core.cli.registry import ShellContext
    from trace_core.devices import synthetic
    from trace_core.imaging.domain import ImagingState
    from trace_core.imaging.service import ImagingService

    case = service.create_case(CaseCreateDto(title="Imaging Shell", lead_examiner="Examiner"))
    source = synthetic.write_disk(Path(tmp_path) / "fixture.dd", size=1024)
    handler = CaseShellCommandHandler()
    context = ShellContext(service=service)
    monkeypatch.setattr("trace_core.cases.shell_imaging.prompt_confirm", lambda *a, **k: True)

    assert handler.execute("imaging-reserve", [case.number], context) is True
    reserved = ImagingService(service.session_manager).list_for_case(case.number)[0]
    assert str(reserved.id) in capsys.readouterr().out

    assert handler.execute("imaging-acquire", [case.number, "--source", str(source)], context) is True
    assert "byte-verified" in capsys.readouterr().out
    assert ImagingService(service.session_manager).list_for_case(case.number)[0].state is ImagingState.BYTE_VERIFIED

    second = ImagingService(service.session_manager).reserve(case.number)
    assert handler.execute("imaging-abandon", [str(second.id)], context) is True
    assert "abandoned" in capsys.readouterr().out


def test_shell_review_toggles_the_case_status(
    service: CaseService, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.cases.domain import CaseStatus
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cli.shell import InteractiveShell

    service.create_case(CaseCreateDto(number="2026-RV-0001", title="Review Shell", lead_examiner="Inv"))
    shell = InteractiveShell()
    shell.service = service
    monkeypatch.setattr("trace_core.cases.shell_interactive.prompt_confirm", lambda *a, **k: True)

    shell.execute_line("case review 2026-RV-0001")
    assert "moved under review." in capsys.readouterr().out
    assert service.get_case("2026-RV-0001").status is CaseStatus.UNDER_REVIEW

    shell.execute_line("case review --resume 2026-RV-0001")
    assert "returned to active work." in capsys.readouterr().out
    assert service.get_case("2026-RV-0001").status is CaseStatus.OPEN


def test_shell_list_limit_offset_recent_parity(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify shell list honors --limit/--offset/--recent like the Typer CLI."""
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cli.shell import InteractiveShell
    from trace_core.core.clock import reset_clock, set_clock

    set_clock(TickClock())
    try:
        for i in range(1, 4):
            service.create_case(CaseCreateDto(number=f"2026-LIM-{i:04d}", title=f"Limit Case {i}", lead_examiner="Ex"))
    finally:
        reset_clock()
    shell = InteractiveShell()
    shell.service = service

    shell.execute_line("case list --limit 1")
    assert "2026-LIM-0003" in capsys.readouterr().out

    shell.execute_line("case list --limit 1 --offset 1")
    assert "2026-LIM-0002" in capsys.readouterr().out

    shell.execute_line("case list --recent")
    assert "2026-LIM-0003" in capsys.readouterr().out

    shell.execute_line("case list --limit x")
    assert "Invalid integer" in capsys.readouterr().out


def test_equals_flag_forms() -> None:
    """Shell flags accept `--flag value` and `--flag=value` identically."""
    from trace_core.core.cli.args import extract_flag_value, has_flag

    assert extract_flag_value(["--output=json"], "--output", "-o") == "json"
    assert extract_flag_value(["--output", "json"], "--output", "-o") == "json"
    assert extract_flag_value(["-o=json"], "--output", "-o") == "json"
    assert extract_flag_value(["--output"], "--output", "-o") is None
    assert has_flag(["--purge=true"], "--purge") is True
    assert has_flag(["--purge"], "--purge") is True
    assert has_flag(["--limit", "10"], "--limit") is True
    assert has_flag(["--limitless", "10"], "--limit") is False


def test_output_format_rejects_unknown() -> None:
    """Unknown --output values fail loudly instead of silently becoming table."""
    from trace_core.core.cli.output import parse_output_format
    from trace_core.core.errors import ValidationError

    assert parse_output_format(["--output", "json"]) == "json"
    assert parse_output_format(["-o=json"]) == "json"
    assert parse_output_format([]) == "table"
    with pytest.raises(ValidationError, match="Invalid output format"):
        parse_output_format(["--output", "xml"])


def test_ghost_suggestion_case_insensitive() -> None:
    """Ghost text matches case-insensitively like completions do."""
    from trace_core.cli.suggest import TraceAutoSuggest

    shell = InteractiveShell()
    suggested = TraceAutoSuggest(shell)._suggest_from_defaults("Case")
    assert suggested is not None
    assert suggested.text == " list"


def test_shell_unknown_suggests_correction(service: CaseService, capsys: pytest.CaptureFixture[str]) -> None:
    shell = InteractiveShell()
    shell.service = service
    shell.execute_line("udpate")
    assert "Did you mean `update`?" in capsys.readouterr().out
    shell.execute_line("xyzzy")
    assert "Type `help` for command list." in capsys.readouterr().out


def test_shell_help_shows_pending_update(
    service: CaseService, capsys: pytest.CaptureFixture[str], temp_storage_root
) -> None:
    from trace_core.updates import cache as check_cache
    from trace_core.updates.checker import get_installed_version

    _ = temp_storage_root
    check_cache.write_check_cache(
        {
            "manifest_path": "x",
            "channel": "stable",
            "payload": {"current": get_installed_version(), "available": True, "target": "9.9.9"},
        }
    )
    shell = InteractiveShell()
    shell.service = service
    shell.execute_line("help")
    assert "Update 9.9.9 available" in capsys.readouterr().out


def test_uninstall_rejects_an_unknown_action() -> None:
    from trace_core.core.cli.registry import ShellContext
    from trace_core.core.cli.uninstall_handler import UninstallShellCommandHandler

    assert UninstallShellCommandHandler().execute("frobnicate", [], ShellContext()) is False


def test_uninstall_redirects_known_flags_to_standalone() -> None:
    from trace_core.core.cli.registry import ShellContext
    from trace_core.core.cli.uninstall_handler import UninstallShellCommandHandler

    handler = UninstallShellCommandHandler()
    assert handler.execute("--purge-data", [], ShellContext()) is True
    assert handler.execute("", [], ShellContext()) is True


def test_the_root_completer_offers_every_registered_command() -> None:
    """Root completion is derived from the registry, so a new handler is reachable at once."""
    from trace_core.cli.shell import InteractiveShell
    from trace_core.cli.suggest import TraceShellCompleter

    shell = InteractiveShell()
    offered = {cmd for cmd, _ in TraceShellCompleter._root_options(shell)}
    assert {h.command_name for h in shell.registry.all_handlers()} <= offered
    for handler in shell.registry.all_handlers():
        for alias in handler.aliases:
            if " " not in alias:
                assert alias in offered


def test_every_console_command_is_reachable_as_a_suggestion() -> None:
    """`recent`/`recents`/`back`/`b` were accepted but absent from the suggestion list."""
    from trace_core.cli.shell import _CONSOLE_COMMANDS, _SHORT_ALIASES, InteractiveShell

    shell = InteractiveShell()
    known = set(shell.registry.known_words()) | set(_CONSOLE_COMMANDS) | set(_SHORT_ALIASES)
    assert {"recent", "recents", "back", "b", "ls", "sh", "ed"} <= known
    assert {"device", "audit", "case"} <= set(shell.registry.known_words())


def test_every_tab_detail_pane_gets_the_same_width_share() -> None:
    """`#device-right` was in the border and padding rules but absent from the width rule."""
    import re

    from trace_core.tui.app import TraceApp

    css = TraceApp.CSS
    blocks = re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    widthed = {sel.strip() for selectors, body in blocks if "width: 2fr" in body for sel in selectors.split(",")}
    padded = {sel.strip() for selectors, body in blocks if "padding: 1 2" in body for sel in selectors.split(",")}
    assert ".pane" in padded
    assert ".pane-right" in widthed


def test_a_multi_word_alias_is_owned_and_completable() -> None:
    """`owns_text` compared one word, so `list cases ` matched nothing and lost its completions."""
    from trace_core.cases.shell_handler import CaseShellCommandHandler
    from trace_core.core.cli.registry import ShellContext

    handler = CaseShellCommandHandler()
    assert handler.owns_text("list cases ") is True
    assert handler.owns_text("list cases") is True
    assert handler.owns_text("list ") is False
    assert handler.get_completions("list cases ", ShellContext())


def test_update_completions_offer_actions_after_the_command_word() -> None:
    from trace_core.core.cli.registry import ShellContext
    from trace_core.updates.shell_handler import UpdateShellCommandHandler

    handler = UpdateShellCommandHandler()
    assert handler.get_completions("update", ShellContext()) == ["check", "install"]
    assert handler.get_completions("update ", ShellContext()) == ["check", "install"]
    assert handler.get_completions("update ch", ShellContext()) == ["check"]


def test_a_handler_ignores_a_line_it_does_not_own() -> None:
    from trace_core.audit.shell_handler import AuditShellCommandHandler
    from trace_core.core.cli.registry import ShellContext

    handler = AuditShellCommandHandler()
    assert handler.owns_text("audit show") is True
    assert handler.get_completions("auditor something", ShellContext()) == []


def test_the_palette_anchor_command_runs_the_check_instead_of_a_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    from trace_core.tui.screens.audit import AuditView

    calls: list[str] = []
    view = AuditView.__new__(AuditView)
    monkeypatch.setattr(AuditView, "action_anchor", lambda self: calls.append("anchor"))
    AuditView.run_command(view, "audit-anchor")
    assert calls == ["anchor"], "the anchor entry must run the check, not describe it"


def test_repl_keeps_windows_device_nodes_verbatim() -> None:
    from trace_core.cli.shell import _split_line

    assert _split_line(r"device inspect \\.\PhysicalDrive0 --allow-real-hardware") == [
        "device",
        "inspect",
        r"\\.\PhysicalDrive0",
        "--allow-real-hardware",
    ]


def test_repl_split_still_honours_quotes_and_rejects_unbalanced() -> None:
    from trace_core.cli.shell import _split_line

    assert _split_line('case list --search "hello world"') == ["case", "list", "--search", "hello world"]
    with pytest.raises(ValueError, match="No closing quotation"):
        _split_line('say "unbalanced')


def test_repl_inspect_reaches_a_backslash_node_verbatim(
    service: CaseService, tmp_path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The transcript that failed: backslashes must survive to the resolver."""
    from trace_core.devices import synthetic
    from trace_core.devices.service import ENV_ADAPTER, ENV_DEVICE_ROOT

    root = tmp_path / "box"
    root.mkdir()
    synthetic.write_disk(root / "disk-a.dd", size=2048)
    monkeypatch.setenv(ENV_ADAPTER, "file")
    monkeypatch.setenv(ENV_DEVICE_ROOT, str(root))
    shell = InteractiveShell(service=service)
    shell.execute_line(rf"device inspect {root}\disk-a.dd --allow-real-hardware")
    assert "not in the current enumeration" not in capsys.readouterr().out


def test_recent_reports_the_failure_instead_of_claiming_there_are_no_cases(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _BrokenService:
        def list_cases(self, *_args: object, **_kwargs: object) -> list[object]:
            raise ConnectionError("connection refused")

    shell = InteractiveShell()
    shell.service = _BrokenService()  # type: ignore[assignment]
    shell.execute_line("recent")
    out = capsys.readouterr().out
    assert "connection refused" in out, (
        "`_show_recent` printed 'No recent cases.' for every failure, so a database "
        f"outage read as an empty caseload: {out}"
    )
    assert "No recent cases." not in out
