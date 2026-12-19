"""Tribunal tests for the shared helpers introduced by the reusability pass."""

import importlib
import inspect
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from trace_core.audit import helpers as audit_helpers
from trace_core.audit import signing as audit_signing
from trace_core.audit import verifier as audit_verifier
from trace_core.cases import domain as cases_domain
from trace_core.cases import service as cases_service
from trace_core.core.cli.exit_codes import EXIT_ERROR, EXIT_SUCCESS
from trace_core.core.domain import InvariantViolationError
from trace_core.core.ui.renderers import console
from trace_core.tui import widgets as tui_widgets
from trace_core.tui.screens import audit as audit_screen
from trace_core.tui.screens import cases as cases_screen
from trace_core.updates import cache as update_cache
from trace_core.updates import checker as update_checker
from trace_core.updates import manifest as update_manifest
from trace_core.updates import renderers as update_renderers
from trace_core.updates import signing as update_signing
from trace_core.updates import stages as update_stages
from trace_core.updates.stages import Stage, StageStatus

audit_shell = importlib.import_module("trace_core.audit.shell_handler")
audit_commands = importlib.import_module("trace_core.audit.commands")

pytestmark = pytest.mark.unit


def _manifest() -> Any:  # type: ignore[no-untyped-def]
    return update_manifest.ReleaseManifest.model_validate(
        {
            "schema": 1,
            "product": "Trace",
            "channel": "stable",
            "version": "0.2.9",
            "release_id": "rel-1",
            "security_update": False,
            "restart_required": False,
            "manifest_signature": "aa",
            "signing_key_id": "ed25519:" + "0" * 16,
            "artifacts": {},
        }
    )


def _source(module) -> str:  # type: ignore[no-untyped-def]
    return inspect.getsource(module)


def test_logging_survives_a_closed_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys

    from trace_core.core import logging as trace_logging

    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stderr", closed)
    trace_logging.configure_logging()
    trace_logging.get_logger().info("still writes")


def test_update_lifecycle_has_one_history_recorder() -> None:
    from trace_core.updates import lifecycle as lifecycle_mod

    src = _source(lifecycle_mod)
    assert src.count("UpdateResultDto(") == 1, "only _record may build the DTO; run()/_run_locked must delegate"
    failure_src = inspect.getsource(lifecycle_mod.UpdateLifecycle._record_failure)
    assert "self._record(" in failure_src, "the failure path must delegate to _record"
    assert "UpdateResultDto(" not in failure_src, "the failure path must not build its own DTO"


def test_update_lifecycle_record_fills_the_invariant_fields() -> None:
    from trace_core.updates.lifecycle import UpdateLifecycle

    lifecycle = UpdateLifecycle("tx-1")
    manifest = _manifest()
    started = datetime(2026, 1, 1, tzinfo=UTC)
    dto = lifecycle._record("0.2.8", manifest, "stable", started, result="SUCCESS")
    assert dto.transaction_id == "tx-1"
    assert dto.release_id == "rel-1"
    assert dto.from_version == "0.2.8"
    assert dto.to_version == "0.2.9"
    assert dto.started_at == started


def test_case_service_audit_hooks_are_built_by_one_factory() -> None:
    src = _source(cases_service)
    assert src.count("_emit(") == 7, "6 mutation sites plus the helper definition"
    assert src.count("uow.before_commit(_audit_hook(") == 1, "only _emit may register an audit hook"
    assert src.count("def _audit_hook(") == 1, "exactly one factory definition"
    assert src.count("def _close_audit_hook(") == 1, "the close hook factory is defined once"
    built: tuple[Any, Any, dict[str, Any], Any] = ("ACTION", object(), {}, object())
    hook = cases_service._audit_hook(lambda: built, "actor", claimed="claimed")
    assert callable(hook)


def test_case_service_close_hook_still_pins_the_ledger_position() -> None:
    src = _source(cases_service)
    assert "close audit hook produced no ledger position" in src
    assert "record_anchor_intent" in src


@pytest.mark.parametrize("view", [cases_screen.CasesView, audit_screen.AuditView])
def test_both_table_views_inherit_one_pane_base(view: type) -> None:  # type: ignore[type-arg]
    assert issubclass(view, tui_widgets.TablePane)
    for attr in ("TABLE_ID", "HEADER_ID", "DETAIL_ID", "SEARCH_ID"):
        assert getattr(view, attr), f"{view.__name__} must declare {attr}"
    assert view.COLUMNS


@pytest.mark.parametrize("view", [cases_screen.CasesView, audit_screen.AuditView])
def test_neither_view_redefines_the_shared_pane_behaviour(view: type) -> None:  # type: ignore[type-arg]
    own = vars(view)
    for shared in ("on_mount", "focus_default", "_repaint_selection", "_selected", "action_search", "_searched"):
        assert shared not in own, f"{view.__name__} redefines {shared}; it must come from TablePane once"


def test_table_pane_leaves_the_two_hooks_to_subclasses() -> None:
    for hook in ("row_cells", "render_detail", "refresh_data"):
        assert getattr(tui_widgets.TablePane, hook).__qualname__.startswith("TablePane.")


def test_update_cache_path_is_the_shared_state_layout() -> None:
    from trace_core.updates.marker import storage_state_path

    assert update_cache.cache_path() == storage_state_path("update-check.json")
    assert update_cache.cache_path().parent.name == "state"


def test_check_payload_is_shared_by_both_check_paths() -> None:
    src = _source(update_checker)
    assert src.count('"minimum_supported_version": ') == 1
    assert "_check_payload(" in src
    manifest = _manifest()
    payload = update_checker._check_payload("0.2.8", manifest, available=True, installable=False, block_reason="held")
    assert payload["target"] is manifest.version
    assert payload["installable"] is False
    assert payload["block_reason"] == "held"
    blocked = update_checker._check_payload(
        "0.2.8", manifest, available=False, installable=True, block_reason="ignored"
    )
    assert blocked["target"] is None
    assert blocked["installable"] is False
    assert blocked["block_reason"] is None


def test_signature_verification_has_one_guarded_body() -> None:
    src = _source(update_signing)
    assert src.count("Ed25519PublicKey.from_public_bytes(raw_pub).verify") == 1
    assert "missing {subject} signing key" in src


@pytest.mark.parametrize("subject", ["manifest", "artifact"])
def test_signature_guard_messages_name_the_subject(subject: str) -> None:
    from trace_core.updates.errors import UpdateVerificationError

    with pytest.raises(UpdateVerificationError, match=f"missing {subject} signing key"):
        update_signing._verify_signature(None, "aa", b"data", subject)
    with pytest.raises(UpdateVerificationError, match=f"missing {subject} signature"):
        update_signing._verify_signature(f"ed25519:{'0' * 16}", None, b"data", subject)


def test_stage_label_is_one_map_shared_by_every_surface():
    for stage in Stage:
        assert update_stages.stage_label(stage) == update_stages.STAGE_LABEL[stage]
    # The map used to exist three times over (active/done/failed) with identical contents.
    assert not [name for name in dir(update_stages) if name.endswith("_LABEL") and name != "STAGE_LABEL"], (
        "a status-specific label map came back; the label must not vary with status"
    )


def test_stage_line_consumers_read_the_shared_map():
    """Stage labels come from the shared helper, never a private copy.

    The update popup owns stage labels, so no TUI module may reintroduce a private
    STAGE_DONE_LABEL copy.
    """
    assert "stage_label" in _source(update_renderers)
    tui_root = Path(__file__).resolve().parents[2] / "src" / "trace_core" / "tui"
    offenders = [path.name for path in tui_root.rglob("*.py") if "STAGE_DONE_LABEL" in path.read_text("utf-8")]
    assert not offenders, f"a private STAGE_DONE_LABEL copy came back in {offenders}"


def test_step_line_renders_a_glyph_for_every_status():
    """A status must render as its glyph, never as the enum's own name.

    step_line used to take a glyph and reverse-map it to a status, so callers that passed
    the status rendered the words pending/active/done/failed where a glyph belonged.
    """
    from rich.console import Console

    from trace_core.core.ui.renderers import step_line

    console = Console(force_terminal=False, width=40)
    for status in StageStatus:
        rendered = step_line(status, "Label").plain
        assert rendered == f"│ {update_stages.stage_glyph(status)} Label"
        assert str(status) not in rendered
        assert console is not None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("  Laptop SSD  ", "Laptop SSD"), ("with\x00control", "withcontrol")],
)
def test_required_text_normalises_like_the_case_fields(value: str, expected: str) -> None:
    assert cases_domain._required_text(value, "empty") == expected


def test_required_text_rejects_an_empty_result() -> None:
    with pytest.raises(InvariantViolationError, match="empty"):
        cases_domain._required_text("   \x00 ", "empty")


def test_case_entity_fields_use_the_shared_required_text_rule() -> None:
    from pydantic import ValidationError

    from trace_core.cases.domain import Case

    with pytest.raises(ValidationError, match="Case title cannot be empty."):
        Case(number="2026-CR-0001", title="   ", lead_examiner="Ex")
    with pytest.raises(ValidationError, match="Lead examiner cannot be empty."):
        Case(number="2026-CR-0001", title="T", lead_examiner="  \x07 ")


def test_report_bundle_is_the_only_export_tail() -> None:
    assert callable(audit_helpers.report_bundle)
    assert audit_commands.__name__.endswith("commands")
    for module in (audit_commands, audit_shell):
        src = _source(module)
        assert "report_bundle(" in src
        assert 'console.print(f"[dim]{path}[/dim]")' not in src


def test_audit_signing_still_fails_closed_on_unknown_keys() -> None:
    assert audit_signing.verify_bytes("ed25519:deadbeefdeadbeef", b"data", "ff") is False
    assert audit_verifier.verify_event("{}", "0" * 64, "0" * 64, "0" * 64, 1) is False


def test_cache_path_stays_under_storage(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "storage_root", tmp_path, raising=False)
    assert str(update_cache.cache_path()).startswith(str(tmp_path))


def _fake_tty(monkeypatch: Any, stdin: bool, stdout: bool) -> None:  # type: ignore[no-untyped-def]
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: stdin, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout, raising=False)


def test_interactive_terminal_needs_both_streams(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core.cli.args import interactive_terminal

    _fake_tty(monkeypatch, True, True)
    assert interactive_terminal() is True
    _fake_tty(monkeypatch, True, False)
    assert interactive_terminal() is False
    _fake_tty(monkeypatch, False, True)
    assert interactive_terminal() is False
    _fake_tty(monkeypatch, False, False)
    assert interactive_terminal() is False


def test_every_interactive_guard_goes_through_the_shared_helper() -> None:
    """No surface may keep a private isatty check; the three had drifted apart."""
    import sys

    from trace_core.core.cli import uninstall
    from trace_core.updates import commands as update_commands

    for module in (audit_helpers, uninstall, update_commands):
        assert "isatty" not in _source(module), module.__name__
    assert sys.modules["trace_core.core.cli.args"].interactive_terminal is not None
    assert audit_helpers._is_interactive() is not None


def test_uninstall_refuses_an_interactive_prompt_without_yes(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Only the refusal path is exercised: the affirmative path runs the uninstaller."""
    from typer.testing import CliRunner

    from trace_core.cli.main import app
    from trace_core.core.cli import uninstall

    monkeypatch.setattr(uninstall, "interactive_terminal", lambda: False)
    res = CliRunner().invoke(app, ["uninstall"])
    assert res.exit_code == 2
    # Rich highlights the flag inside the error card, and whether the SGR codes land
    # inside the word depends on the console width, so compare on the plain text.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    assert "refusing interactive uninstall" in plain
    assert "--yes" in plain


def test_uninstall_prompts_only_when_both_streams_are_terminals(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """With a terminal available it reaches the confirm, and declining never uninstalls."""
    from typer.testing import CliRunner

    from trace_core.cli.main import app
    from trace_core.core.cli import uninstall

    def _must_not_run(purge: bool) -> int:
        raise AssertionError("uninstaller ran after a declined confirmation")

    monkeypatch.setattr(uninstall, "interactive_terminal", lambda: True)
    monkeypatch.setattr(uninstall, "run_uninstall", _must_not_run)
    res = CliRunner().invoke(app, ["uninstall"], input="n\n")
    assert res.exit_code == 0


def test_the_prompt_names_backups_because_install_holds_them(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The confirm said "storage and database are kept" while `install`, which holds
    releases/ and backups/, was deleted. The prompt must name what is actually lost."""
    from typer.testing import CliRunner

    from trace_core.cli.main import app
    from trace_core.core.cli import uninstall

    monkeypatch.setattr(uninstall, "interactive_terminal", lambda: True)
    monkeypatch.setattr(uninstall, "run_uninstall", lambda purge: 0)
    res = CliRunner().invoke(app, ["uninstall"], input="n\n")
    out = res.stdout + str(res.output)
    assert "backup" in out.lower(), out
    assert "kept" in out.lower(), out


def test_uninstall_removes_the_launcher_last_so_a_failure_leaves_trace_usable(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A partial uninstall must not remove the only tool the operator has to fix it."""
    from trace_core.core.cli import uninstall

    home = tmp_path / "home"
    (home / ".trace" / "install" / "backups").mkdir(parents=True)
    (home / ".trace" / "install" / "backups" / "trace-backup.db").write_bytes(b"x")
    (home / ".trace" / "app").mkdir(parents=True)
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / "trace"
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(uninstall, "_trace_root", lambda: home / ".trace")
    monkeypatch.setattr(uninstall, "_shim_paths", lambda: [shim])

    def _blocked(path, **kwargs):
        raise OSError("folder is in use")

    monkeypatch.setattr(uninstall.shutil, "rmtree", _blocked)
    code = uninstall.run_uninstall(purge_data=False)
    assert code == EXIT_ERROR, "a failed removal must not report success"
    assert shim.exists(), "the launcher must survive a failed uninstall"
    assert (home / ".trace" / "app").exists(), "the app must survive so trace still runs"


def test_uninstall_removes_a_read_only_file_inside_the_tree(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """`trace uninstall` died with WinError 5 on a git pack file. Git marks pack files
    read-only, and Windows refuses to delete a read-only file, so the whole app tree
    survived. Clearing the bit must let the removal finish rather than be reported as
    a partial uninstall."""
    from trace_core.core.cli import uninstall

    app = tmp_path / ".trace" / "app"
    pack = app / ".git" / "objects" / "pack"
    pack.mkdir(parents=True)
    idx = pack / "pack-55137ca44969b56f68abec7204667312891d8599.idx"
    idx.write_bytes(b"idx")
    idx.chmod(0o444)

    assert uninstall._remove(app) is True, "a read-only file must not block removal"
    assert not app.exists()


def test_uninstall_removes_a_read_only_file_target(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The launcher itself can be read-only; the single-file path needs the same repair."""
    from trace_core.core.cli import uninstall

    shim = tmp_path / "trace"
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    shim.chmod(0o444)

    assert uninstall._remove(shim) is True
    assert not shim.exists()


def test_uninstall_reports_a_failure_instead_of_printing_nothing(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Silent failure was the original defect: nothing was printed for a partial delete."""
    from trace_core.core.cli import uninstall

    home = tmp_path / "home"
    (home / ".trace" / "install").mkdir(parents=True)
    (home / ".trace" / "app").mkdir(parents=True)
    monkeypatch.setattr(uninstall, "_trace_root", lambda: home / ".trace")
    monkeypatch.setattr(uninstall, "_shim_paths", lambda: [])

    def _blocked(path, **kwargs):
        raise OSError("folder is in use")

    monkeypatch.setattr(uninstall.shutil, "rmtree", _blocked)
    with console.capture() as capture:
        code = uninstall.run_uninstall(purge_data=False)
    out = capture.get()
    assert code == EXIT_ERROR
    assert "Couldn't remove" in out, out
    assert "install" in out, out


def test_purge_data_removes_storage_and_trust_not_just_the_app(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core.cli import uninstall

    home = tmp_path / "home"
    for target in ("app", "install", "releases", "backups", "storage", "trust"):
        (home / ".trace" / target).mkdir(parents=True)
    monkeypatch.setattr(uninstall, "_trace_root", lambda: home / ".trace")
    monkeypatch.setattr(uninstall, "_shim_paths", lambda: [])

    code = uninstall.run_uninstall(purge_data=True)

    assert code == EXIT_SUCCESS
    root = home / ".trace"
    assert not (root / "storage").exists(), "purge must delete the evidence tree"
    assert not (root / "trust").exists(), "purge must delete the signing keys"
    assert not (root / "app").exists()


def test_plain_uninstall_keeps_storage_and_trust(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core.cli import uninstall

    home = tmp_path / "home"
    for target in ("app", "install", "storage", "trust"):
        (home / ".trace" / target).mkdir(parents=True)
    monkeypatch.setattr(uninstall, "_trace_root", lambda: home / ".trace")
    monkeypatch.setattr(uninstall, "_shim_paths", lambda: [])

    code = uninstall.run_uninstall(purge_data=False)

    assert code == EXIT_SUCCESS
    root = home / ".trace"
    assert (root / "storage").is_dir(), "a plain uninstall must keep the evidence tree"
    assert (root / "trust").is_dir(), "a plain uninstall must keep the signing keys"
    assert not (root / "app").exists()


def test_a_blocked_purge_target_is_reported_and_keeps_the_launcher(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Partial failure during a purge must be loud, keep the launcher, and still attempt the rest."""
    from trace_core.core.cli import uninstall

    home = tmp_path / "home"
    storage = home / ".trace" / "storage"
    storage.mkdir(parents=True)
    trust = home / ".trace" / "trust"
    trust.mkdir(parents=True)
    (home / ".trace" / "app").mkdir(parents=True)
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / "trace"
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(uninstall, "_trace_root", lambda: home / ".trace")
    monkeypatch.setattr(uninstall, "_shim_paths", lambda: [shim])

    real_remove = uninstall._remove

    def _locked_storage(path):
        if path.name == "storage":
            return False
        return real_remove(path)

    monkeypatch.setattr(uninstall, "_remove", _locked_storage)
    with console.capture() as capture:
        code = uninstall.run_uninstall(purge_data=True)
    out = capture.get()

    assert code == EXIT_ERROR
    assert "Couldn't remove" in out, out
    assert "storage" in out, out
    assert shim.exists(), "the launcher must survive a partial purge"
    assert storage.exists()
    assert not trust.exists(), "a blocked storage must not skip the remaining purge target"


def test_a_launcher_that_cannot_be_removed_is_an_error_exit(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from trace_core.core.cli import uninstall

    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / "trace"
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(uninstall, "_trace_root", lambda: home / ".trace")
    monkeypatch.setattr(uninstall, "_shim_paths", lambda: [shim])
    monkeypatch.setattr(uninstall, "_remove", lambda path: False)
    with console.capture() as capture:
        code = uninstall.run_uninstall(purge_data=False)
    out = capture.get()
    assert code == EXIT_ERROR
    assert "launcher" in out, out
