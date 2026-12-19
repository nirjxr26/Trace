"""Pilot tests for the fullscreen console: mount, navigate, dossier, verify, db."""

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import DataTable

from tests.helpers import TickClock, _settle, _text
from trace_core.cases.dto import CaseCreateDto
from trace_core.cases.service import CaseService
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.tui.app import TraceApp

pytestmark = [pytest.mark.unit, pytest.mark.anyio]


def _seed_cases(session_manager: DatabaseSessionManager) -> DatabaseSessionManager:
    """Two cases (one edited) in the given database."""
    from trace_core.core.clock import reset_clock, set_clock

    set_clock(TickClock())
    try:
        svc = CaseService(session_manager)
        svc.create_case(CaseCreateDto(title="Alpha", lead_examiner="Ex"))
        created = svc.create_case(CaseCreateDto(title="Beta", lead_examiner="Ex"))
        from trace_core.cases.dto import CaseUpdateDto

        svc.update_case(created.number, CaseUpdateDto(notes="touched"))
        return session_manager
    finally:
        reset_clock()


@pytest.fixture
def seeded_manager(session_manager: DatabaseSessionManager) -> DatabaseSessionManager:
    return _seed_cases(session_manager)


@pytest.fixture
def seeded_file_manager(file_session_manager: DatabaseSessionManager) -> DatabaseSessionManager:
    return _seed_cases(file_session_manager)


async def test_tui_pilot_flow(seeded_manager: DatabaseSessionManager) -> None:
    """Mount → cases listed → cursor moves dossier → audit → settings sections."""
    from textual.widgets import DataTable, Static, TabbedContent

    app = TraceApp(seeded_manager)
    async with app.run_test(size=(110, 30)) as pilot:
        table = app.query_one("#case-table", DataTable)
        assert table.row_count == 2
        # ensure table has focus so arrows move the cursor, not the tab bar
        table.focus()
        await pilot.pause()
        assert "Beta" in _text(app.query_one("#case-dossier", Static))
        await pilot.pause()
        shot = app.export_screenshot()
        assert "2026-CR-0001" in shot
        assert "2026-CR-0002" in shot
        assert "Status" in shot
        assert "─" in shot

        await pilot.press("down")
        await pilot.pause()
        assert "Alpha" in _text(app.query_one("#case-dossier", Static))

        await pilot.press("4")
        await pilot.pause()
        assert app.query_one(TabbedContent).active == "audit"
        audit_table = app.query_one("#audit-table", DataTable)
        assert audit_table.row_count == 3
        assert len(audit_table.columns) == 2
        audit_rows = [str(cell) for i in range(audit_table.row_count) for cell in audit_table.get_row_at(i)]
        assert any("Case Updated" in cell for cell in audit_rows), audit_rows
        assert "Case details updated" in _text(app.query_one("#audit-detail", Static))
        assert "Seq" in app.export_screenshot()

        app._palette_done("app-status")
        await pilot.pause()
        from trace_core.tui.status import StatusModal

        assert isinstance(app.screen, StatusModal)
        from textual.widgets import ListView

        rows = [child.id for child in app.screen.query_one("#palette-list", ListView).children]
        assert rows == ["row-database", "row-updates", "row-system", "row-integrity"]


async def test_modals_back_out_on_escape(seeded_manager: DatabaseSessionManager) -> None:
    """Every modal backs out on Esc — nobody gets stuck in a form."""
    from trace_core.tui.forms import CaseForm, TypedConfirmModal, YesNoModal
    from trace_core.tui.palette import KeysModal, PaletteModal

    app = TraceApp(seeded_manager)
    async with app.run_test() as pilot:
        for modal in (
            CaseForm(),
            TypedConfirmModal("Seal?", "2026-CR-0001"),
            YesNoModal("Archive?"),
            KeysModal(),
            # No constructor argument: the modal reaches the app through `self.app`, and
            # passing one bound it to the Screen's `name` parameter instead. Production opens
            # it the same way, at `app.py:152`.
            PaletteModal(),
        ):
            app.push_screen(modal)
            await pilot.pause()
            assert app.screen is modal
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, type(modal))


async def test_case_form_typing_and_enter_flow() -> None:
    """Focus lands in Title, typing works, Enter advances, last Enter saves."""
    from textual.app import App, ComposeResult
    from textual.widgets import Button

    from trace_core.tui.forms import CaseForm

    class _Host(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self.result: object = "unset"

        def compose(self) -> ComposeResult:
            yield Button("open", id="open")

        def on_mount(self) -> None:
            self.push_screen(CaseForm(), self._done)

        def _done(self, result: object) -> None:
            self.result = result

    app = _Host()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert getattr(app.focused, "id", None) == "field-title"
        await pilot.press(*list("T"), "enter", *list("E"), "enter", "enter", "enter", "enter", "enter")
        await pilot.pause()
        assert isinstance(app.result, dict)
        assert (app.result["title"], app.result["examiner"]) == ("T", "E")


async def test_tui_palette_routing(seeded_manager: DatabaseSessionManager) -> None:
    """Palette command ids route to tabs without typing."""
    app = TraceApp(seeded_manager)
    async with app.run_test():
        from trace_core.tui.status import StatusModal

        for command in ("tab-settings", "tab-integrity", "tab-database"):
            app._palette_done(command)
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, StatusModal)
            app.pop_screen()
            await app.workers.wait_for_complete()
        app._palette_done(None)
        app._palette_done("no-such-command")


@pytest.mark.anyio
async def test_the_device_summary_and_header_carry_no_separating_rule(session_manager) -> None:
    """One divider fewer: the count now sits in the table header, not on its own line."""
    from trace_core.tui.app import TraceApp

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        await pilot.press("2")
        await _settle(app, pilot)
        left = app.screen.query_one("#device-left")
        kinds = [type(w).__name__ for w in left.children]

        assert kinds[:3] == ["Input", "Static", "Static"], (
            f"summary and header must be adjacent with no divider between them: {kinds}"
        )
        from textual.widgets import Static

        summary = app.screen.query_one("#device-summary", Static)
        assert str(summary.content) == "All device types"
        assert str(summary.styles.text_align) == "start", (
            "the kind is a label for the list below it, so it shares the header's column"
        )
        header = app.screen.query_one("#device-header", Static)
        assert summary.region.x == header.region.x, f"kind at x={summary.region.x} but header at x={header.region.x}"
        assert summary.size.height == 1, f"the kind is one caption line, not a band: {summary.size}"
        search = app.screen.query_one("#device-search")
        assert summary.region.y == search.region.y + search.region.height + 1, (
            f"one blank row above the kind: search ends "
            f"{search.region.y + search.region.height}, kind at {summary.region.y}"
        )
        header = app.screen.query_one("#device-header", Static)
        assert header.region.y == summary.region.y + 2, (
            f"and one blank row below it, so it is not top-heavy: "
            f"kind at {summary.region.y}, header at {header.region.y}"
        )


@pytest.mark.anyio
async def test_the_audit_sidebar_search_has_no_divider_below_it(session_manager) -> None:
    from trace_core.tui.app import TraceApp

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()
        await pilot.pause()
        kinds = [type(w).__name__ for w in app.screen.query_one("#audit-left").children]
        assert kinds[:3] == ["Input", "Static", "Static"], f"the search box must not be followed by a rule: {kinds}"


def _painted_columns(strips: list, rows: range) -> dict:  # type: ignore[no-untyped-def]
    """First character column of each needle within the left panel, per row."""
    found: dict = {}
    for y in rows:
        text = strips[y].text[:42]
        for needle in ("Search node or model", "All device types", "Device"):
            index = text.find(needle)
            if index >= 0:
                found[needle] = index
    return found


@pytest.mark.anyio
async def test_every_left_panel_label_shares_one_column(session_manager, device_file_env) -> None:
    """The search box, the kind, the table header and the rows must not each pick their
    own left edge. Measured from painted cells, not from stylesheet declarations, so a
    rule that parses but does not land cannot pass."""
    from trace_core.devices.helpers import do_inspect
    from trace_core.tui.app import TraceApp

    do_inspect(session_manager, str(device_file_env / "disk-a.dd"))

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.press("2")
        await _settle(app, pilot)
        strips = app.screen._compositor.render_strips()
        left = app.screen.query_one("#device-left")
        rows = range(left.region.y, left.region.y + left.region.height)
        columns = _painted_columns(strips, rows)

        assert "Search node or model" in columns, f"search placeholder not painted: {columns}"
        assert "All device types" in columns, f"kind not painted: {columns}"
        assert "Device" in columns, f"header not painted: {columns}"
        assert columns["All device types"] == columns["Device"], f"the kind must sit on the header's column: {columns}"

        row_line = next(strips[y].text[:42] for y in rows if "disk-a.dd" in strips[y].text[:42])
        assert row_line.find("disk-a.dd") == columns["Search node or model"], (
            f"search text must sit on the row text column: "
            f"search {columns['Search node or model']}, row {row_line.find('disk-a.dd')}"
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("key", "table_id"),
    [("1", "case-table"), ("2", "device-table"), ("3", "audit-table")],
)
async def test_no_left_sidebar_shows_a_scrollbar(session_manager, device_file_env, key, table_id) -> None:
    """The left columns are short lists inside a bordered panel; a scrollbar there eats a
    column the model name needs. Asserted on the rendered scrollbar width, and with
    content that genuinely overflows, so a rule that only works when nothing scrolls
    cannot pass."""
    from trace_core.devices.helpers import do_inspect
    from trace_core.tui.app import TraceApp

    do_inspect(session_manager, str(device_file_env / "disk-a.dd"))

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press(key)
        await pilot.pause()
        await pilot.pause()
        table = app.screen.query_one(f"#{table_id}")

        assert table.vertical_scrollbar.outer_size.width == 0, (
            f"{table_id} shows a vertical scrollbar: {table.vertical_scrollbar.outer_size.width} cells wide"
        )
        assert table.horizontal_scrollbar.outer_size.height == 0, f"{table_id} shows a horizontal scrollbar"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("key", "pane_id"),
    [("1", "cases-right"), ("2", "device-right"), ("4", "audit-right")],
)
async def test_no_dossier_shows_a_scrollbar(session_manager, device_file_env, key, pane_id) -> None:  # type: ignore[no-untyped-def]
    """The dossier panes keep scrolling but lose the chrome, like the tables before
    them. Asserted with content that genuinely overflows, so a rule that only works
    when nothing scrolls cannot pass."""
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService
    from trace_core.devices.helpers import do_inspect
    from trace_core.tui.app import TraceApp

    CaseService(session_manager).create_case(CaseCreateDto(title="Dossier", lead_examiner="Ex"))
    do_inspect(session_manager, str(device_file_env / "disk-a.dd"))

    app = TraceApp(session_manager)
    async with app.run_test(size=(60, 16)) as pilot:
        await pilot.press(key)
        await pilot.pause()
        await pilot.pause()
        pane = app.screen.query_one(f"#{pane_id}")
        assert pane.show_vertical_scrollbar, f"{pane_id} has nothing to scroll in this setup"
        assert pane.max_scroll_y > 0, f"{pane_id} is not scrollable in this setup"
        assert pane.vertical_scrollbar.outer_size.width == 0, f"{pane_id} shows a vertical scrollbar"
        assert pane.horizontal_scrollbar.outer_size.height == 0, f"{pane_id} shows a horizontal scrollbar"


@pytest.mark.anyio
async def test_status_popup_uses_palette_layout(session_manager) -> None:
    """The status popup shares the palette CSS and keeps labels and values on one row."""
    from trace_core.tui.app import TraceApp
    from trace_core.tui.palette import PALETTE_CSS
    from trace_core.tui.status import StatusModal

    assert StatusModal.CSS.startswith(PALETTE_CSS)
    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 40)) as pilot:
        app._palette_done("app-status")
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, StatusModal)
        strips = app.screen._compositor.render_strips()
        painted = "\n".join(strip.text for strip in strips)
        assert "Migrate DB" in painted
        assert "Check updates" in painted
        assert "System status" in painted
        assert "Audit integrity" in painted


@pytest.mark.anyio
async def test_hidden_spinner_does_no_render_work(session_manager, monkeypatch) -> None:
    """The update spinner ticked at 12.5 fps forever, Rich-rendering while invisible."""
    from trace_core.tui import widgets as widgets_mod
    from trace_core.tui.app import TraceApp
    from trace_core.tui.widgets import ThothSpinner

    calls = 0
    real_parts = widgets_mod._thoth_parts

    def counting(renderable):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return real_parts(renderable)

    monkeypatch.setattr(widgets_mod, "_thoth_parts", counting)

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        spin = ThothSpinner("Checking")
        await app.mount(spin)
        await pilot.pause()
        assert calls > 0, "a visible spinner must still animate"
        spin.display = False
        await pilot.pause()
        calls = 0
        spin.tick()
        spin.tick()
        assert calls == 0, f"hidden spinner did render work: {calls} renders"
        await spin.remove()
        assert spin._tick_timer is None, "unmounted spinner left its timer running"


@pytest.mark.anyio
async def test_unchanged_refresh_patches_without_clearing(session_manager, monkeypatch) -> None:
    """A refresh that changes nothing must not clear the table - the empty flash and
    cursor jump replayed on every poll, tab switch, and keystroke-pause."""
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService
    from trace_core.tui.app import TraceApp
    from trace_core.tui.screens.cases import CasesView

    numbers = [
        CaseService(session_manager)
        .create_case(CaseCreateDto(title=title, description="d", lead_examiner="Dana"))
        .number
        for title in ("One", "Two")
    ]

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        await pilot.press("1")
        await pilot.pause()
        await pilot.pause()
        table = app.screen.query_one("#case-table", DataTable)
        real_clear = table.clear
        clears = 0

        def counting(*args, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal clears
            clears += 1
            return real_clear(*args, **kwargs)

        monkeypatch.setattr(table, "clear", counting)
        await pilot.press("down")
        await pilot.pause()
        assert table.cursor_row == 1
        app.query_one(CasesView).refresh_data()
        await pilot.pause()
        assert clears == 0, "unchanged refresh cleared the table"
        assert table.cursor_row == 1, "unchanged refresh moved the cursor"
        assert table.row_count == 2
        CaseService(session_manager).close_case(numbers[0], reason="done", closed_by="Dana")
        app.query_one(CasesView).refresh_data()
        await pilot.pause()
        assert clears == 0, "same-keys refresh cleared the table"
        assert "CLOSED" in str(table.get_row_at(1)), "in-place patch did not update content"


@pytest.mark.anyio
async def test_background_tabs_skip_mount_fetch(session_manager, monkeypatch) -> None:
    """Mounting must not fetch for tabs the operator has not opened. The activation
    refresh covers first paint, so a mount-time fetch elsewhere is pure waste -
    including a full ledger verify on the settings tab."""
    from trace_core.tui.app import TraceApp
    from trace_core.tui.screens import audit as audit_mod
    from trace_core.tui.screens import cases as cases_mod
    from trace_core.tui.screens import devices as devices_mod

    counts: dict[str, int] = {}
    for mod, cls_name in (
        (cases_mod, "CasesView"),
        (audit_mod, "AuditView"),
    ):
        cls = getattr(mod, cls_name)
        real = cls.refresh_data

        def counting(self, _real=real, _name=cls_name):  # type: ignore[no-untyped-def]
            counts[_name] = counts.get(_name, 0) + 1
            return _real(self)

        monkeypatch.setattr(cls, "refresh_data", counting)
    real_scan = devices_mod.DevicesView._start_scan

    def counting_scan(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        counts["DevicesView"] = counts.get("DevicesView", 0) + 1
        return real_scan(self, *args, **kwargs)

    monkeypatch.setattr(devices_mod.DevicesView, "_start_scan", counting_scan)

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.pause()
        assert counts.get("DevicesView", 0) == 0, f"devices fetched before visit: {counts}"
        assert counts.get("AuditView", 0) == 0, f"audit fetched before visit: {counts}"
        assert counts.get("CasesView", 0) >= 1, "initial tab never fetched"
        for key in ("2", "3", "4"):
            await pilot.press(key)
            await pilot.pause()
            await pilot.pause()
        await _settle(app, pilot)
        assert counts.get("DevicesView", 0) >= 1, "devices tab blank after visit"
        assert counts.get("AuditView", 0) >= 1, "audit tab blank after visit"


@asynccontextmanager
async def _refused_case_delete_app(
    seeded_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[Any, Pilot, list[tuple[str, dict]]], None]:
    from trace_core.cases.service import CaseService
    from trace_core.tui.screens.cases import CasesView

    app = TraceApp(seeded_manager)
    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        view = app.query_one(CasesView)
        monkeypatch.setattr(CaseService, "delete_case", lambda self, *args, **kwargs: False)
        notices: list[tuple[str, dict]] = []
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append((message, kwargs)))
        yield view, pilot, notices


async def test_a_refused_archive_reports_failure_instead_of_success(
    seeded_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _refused_case_delete_app(seeded_manager, monkeypatch) as (view, pilot, notices):
        view._archived("2026-CR-0001")
        await pilot.pause()

    assert any(kw.get("severity") == "error" and "does not exist" in msg for msg, kw in notices), notices
    assert not any("archived." in msg for msg, _ in notices), notices


async def test_a_refused_purge_reports_failure_instead_of_success(
    seeded_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _refused_case_delete_app(seeded_manager, monkeypatch) as (view, pilot, notices):
        view._purged("2026-CR-0001")
        await pilot.pause()

    assert any(kw.get("severity") == "error" and "does not exist" in msg for msg, kw in notices), notices
    assert not any("purged." in msg for msg, _ in notices), notices


async def test_review_moves_and_returns_the_case(seeded_manager: DatabaseSessionManager) -> None:
    from trace_core.cases.domain import CaseStatus
    from trace_core.cases.service import CaseService
    from trace_core.tui.screens.cases import CasesView

    app = TraceApp(seeded_manager)
    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        view = app.query_one(CasesView)
        view._reviewed("2026-CR-0001", False)
        await pilot.pause()
        assert CaseService(seeded_manager).get_case("2026-CR-0001").status is CaseStatus.UNDER_REVIEW

        view._reviewed("2026-CR-0001", True)
        await pilot.pause()
        assert CaseService(seeded_manager).get_case("2026-CR-0001").status is CaseStatus.OPEN


@asynccontextmanager
async def _audit_tab_with_one_event(
    session_manager: DatabaseSessionManager,
) -> AsyncGenerator[tuple[TraceApp, Pilot], None]:
    from trace_core.audit.domain import AuditAction
    from trace_core.audit.repository import SqlAlchemyAuditRepository

    with session_manager.session() as session:
        SqlAlchemyAuditRepository(session).append(
            AuditAction.CASE_CREATED, "Ex", "2026-CR-0001", None, {}, subject_type="case"
        )
        session.commit()

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.press("4")
        await pilot.pause()
        yield app, pilot


async def _audit_detail(app: TraceApp, pilot: Pilot) -> str:
    from textual.widgets import Static

    from trace_core.tui.screens.audit import AuditView

    app.query_one(AuditView).render_detail()
    await pilot.pause()
    return _text(app.query_one("#audit-detail", Static))


async def test_the_audit_pane_marks_an_unreadable_payload(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _audit_tab_with_one_event(session_manager) as (app, pilot):
        monkeypatch.setattr("trace_core.tui.screens.audit.parse_details", lambda payload: None)
        detail = await _audit_detail(app, pilot)

    assert "unreadable — details cannot be shown" in detail, detail


async def test_the_audit_pane_names_a_key_problem_instead_of_a_mismatch_dot(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    async with _audit_tab_with_one_event(session_manager) as (app, pilot):
        monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
        detail = await _audit_detail(app, pilot)

    assert "Key unavailable" in detail, (
        "a row whose signature fails only because a different key is active must name the "
        f"key, not render the bare mismatch dot: {detail}"
    )
    assert "Mismatch" not in detail, detail
    assert "not evidence of tampering" in detail, detail


def test_the_palette_and_keys_offer_only_what_the_tui_runs() -> None:
    from trace_core.tui.palette import COMMANDS, KeysModal

    names = {entry[0] for entry in COMMANDS}
    assert {"app-status", "audit-anchor"} <= names
    assert not {"updates-install", "uninstall", "database-migrate", "updates-check"} & names, (
        "settings actions live in the status popup, not as palette commands"
    )
    advertised = " ".join(f"{key} {description}" for _, items in KeysModal.groups() for key, description in items)
    assert "install update" not in advertised


async def test_ctrl_p_opens_trace_palette_not_the_textual_default(
    session_manager: DatabaseSessionManager,
) -> None:
    from trace_core.tui.palette import PaletteModal

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        assert app.ENABLE_COMMAND_PALETTE is False
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, PaletteModal)


def test_palette_action_titles_are_short() -> None:
    from trace_core.tui.palette import COMMANDS

    assert all(len(label) <= 18 for _, label, _ in COMMANDS)
    assert all(" — " not in label for _, label, _ in COMMANDS)


async def test_palette_shows_only_the_active_tab_commands(
    session_manager: DatabaseSessionManager,
) -> None:
    from textual.widgets import Input, ListView

    from trace_core.tui.palette import PaletteModal, command_scope

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        modal = PaletteModal("imaging")
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        children = list(view.children)
        heads = [str(child.query_one(".group-label").render()) for child in children if "group-head" in child.classes]
        assert heads == ["In this tab", "Settings"]
        ids = [child.id for child in children if child.id]
        assert ids
        assert all(command == "app-status" or command_scope(command) == "imaging" for command in ids)
        assert "app-status" in ids

        modal.query_one("#palette-input", Input).value = "seal"
        await pilot.pause()
        found = [child.id for child in view.children if child.id]
        assert "imaging-seal" in found
        assert all(command == "app-status" or command_scope(command) == "imaging" for command in found)


async def test_palette_arrow_keys_move_the_highlight(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import ListView

    from trace_core.tui.palette import PaletteModal

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        modal = PaletteModal("devices")
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        first = view.index
        assert first is not None
        await pilot.press("down")
        await pilot.pause()
        assert view.index == first + 1
        await pilot.press("up")
        await pilot.pause()
        assert view.index == first


async def test_palette_search_boosts_the_active_tab(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import Input, ListView

    from trace_core.tui.palette import PaletteModal, command_scope

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        modal = PaletteModal("imaging")
        app.push_screen(modal)
        await pilot.pause()
        modal.query_one("#palette-input", Input).value = "seal"
        await pilot.pause()
        await pilot.pause()
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        ids = [child.id for child in view.children if child.id]
        assert ids[0] == "imaging-seal"
        assert all(command_scope(command) == "imaging" for command in ids)
        first_label = view.children[1].query_one(".cmd-label")
        assert "Seal image" in str(first_label.render())


async def test_palette_command_switches_to_its_tab_before_running(
    session_manager: DatabaseSessionManager,
) -> None:
    from textual.widgets import TabbedContent

    app = TraceApp(session_manager)
    async with app.run_test() as pilot:
        await pilot.press("3")
        await pilot.pause()
        assert app.query_one(TabbedContent).active == "imaging"
        app._palette_done("case-recent")
        await pilot.pause()
        assert app.query_one(TabbedContent).active == "cases"


def test_the_header_count_stays_within_the_table_width() -> None:
    from trace_core.tui.theme import header_with_count

    columns = (("Device", 15), ("Size", 9))
    span = 1 + sum(width for _, width in columns) + 2 * (len(columns) - 1)
    for count in (1, 12, 100, 999):
        line = header_with_count(columns, count)
        assert line.endswith(f"· {count}")
        assert len(line) <= span, f"count {count} pushed the header past the table's own width: {line!r}"


async def test_the_anchor_command_verifies_a_file_and_reports_the_verdict(
    seeded_file_manager: DatabaseSessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import Input

    from trace_core.audit.service import AuditService
    from trace_core.audit.signing import sign_bytes
    from trace_core.core.canonical import canonical_json
    from trace_core.tui.screens.audit import AuditView

    svc = AuditService(seeded_file_manager)
    seq, chain = svc.head()
    envelope = {"last_seq": seq, "last_chain": chain}
    key_id, signature = sign_bytes(canonical_json(envelope))
    anchor = tmp_path / "anchor.json"
    anchor.write_text(json.dumps({**envelope, "key_id": key_id, "signature": signature}), encoding="utf-8")

    app = TraceApp(seeded_file_manager)
    notices: list[tuple[str, dict]] = []
    async with app.run_test(size=(120, 32)) as pilot:
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append((message, kwargs)))
        await pilot.press("4")
        await pilot.pause()
        app.query_one(AuditView).run_command("audit-anchor")
        await pilot.pause()
        app.screen.query_one("#text-input", Input).value = str(anchor)
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
            if notices:
                break

    assert notices, "the anchor check must report a verdict"
    assert "tail matches" in notices[0][0], notices
    assert notices[0][1].get("severity") != "error", notices


async def _export_detail(pilot: Pilot, modal, needle: str) -> str:  # type: ignore[no-untyped-def]
    from textual.widgets import Static

    for _ in range(40):
        await pilot.pause()
        text = _text(modal.query_one("#export-detail", Static))
        if needle in text:
            return text
    return _text(modal.query_one("#export-detail", Static))


def _hub_rows(modal) -> list[tuple[str, str, bool]]:  # type: ignore[no-untyped-def]
    from textual.widgets import ListItem, ListView, Static

    rows: list[tuple[str, str, bool]] = []
    for item in modal.query_one("#palette-list", ListView).children:
        assert isinstance(item, ListItem)
        rows.append(
            (
                _text(item.query_one(".cmd-label", Static)),
                _text(item.query_one(".cmd-value", Static)),
                item.disabled,
            )
        )
    return rows


async def test_audit_export_opens_the_palette_chooser(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import Static

    from trace_core.tui.forms import ExportHubModal
    from trace_core.tui.screens.audit import AuditView

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.press("4")
        await pilot.pause()
        app.query_one(AuditView).action_export()
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, ExportHubModal)
        assert modal.query_one("#palette-box")
        assert modal.query_one("#palette-head")
        assert _text(modal.query_one("#palette-esc", Static)) == "esc"
        assert not modal.query("#export-scope"), "the ledger scope line is gone"
        rows = _hub_rows(modal)
        assert [row[0] for row in rows] == ["Export bundle", "Decrypt sealed bundle", "Verify bundle"]
        assert all(not row[2] for row in rows), "no dead last-export row"


async def test_export_drills_in_and_escape_goes_back(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import ListView, Static

    from trace_core.tui.forms import ExportHubModal

    app = TraceApp(session_manager)
    results: list[str | None] = []
    async with app.run_test(size=(120, 32)) as pilot:
        modal = ExportHubModal()
        app.push_screen(modal, results.append)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 0
        await pilot.press("enter")
        await pilot.pause()
        assert _text(modal.query_one("#export-title", Static)) == "Export › Export bundle"
        assert [row[0] for row in _hub_rows(modal)] == [
            "Profile",
            "Format",
            "Encrypt",
            "Compress",
            "Attached files",
            "Case",
            "Advanced filters",
            "Export bundle",
        ]
        view.index = 0
        await pilot.press("enter")
        await pilot.pause()
        assert [row[0] for row in _hub_rows(modal)] == [
            "Audit ledger (full)",
            "Audit extract",
            "Case dossier",
            "Device export",
            "Imaging export",
        ]
        await pilot.press("escape")
        await pilot.pause()
        assert _hub_rows(modal)[0][0] == "Profile"
        await pilot.press("escape")
        await pilot.pause()
        assert _hub_rows(modal)[0][0] == "Export bundle"
        assert _hub_rows(modal)[1][0] == "Decrypt sealed bundle"
        await pilot.press("escape")
        await pilot.pause()
        assert results == [None]


async def test_export_options_step_with_left_and_right(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import ListView

    from trace_core.tui.forms import ExportHubModal

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        modal = ExportHubModal()
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 0
        await pilot.press("enter")
        await pilot.pause()
        view.index = 3
        gzip_item = view.children[3]
        await pilot.press("right")
        await pilot.pause()
        assert view.children[3] is gzip_item, "the row is updated in place, not rebuilt"
        assert _hub_rows(modal)[3][1] == "◀ yes ▶"
        await pilot.press("left")
        await pilot.pause()
        assert _hub_rows(modal)[3][1] == "◀ no ▶"
        view.index = 1
        await pilot.press("right")
        await pilot.pause()
        assert _hub_rows(modal)[1][1] == "◀ JSON Lines (.jsonl) ▶"
        assert "Compress" not in [row[0] for row in _hub_rows(modal)], "bundle-only rows are hidden"
        await pilot.press("left")
        await pilot.pause()
        assert _hub_rows(modal)[1][1] == "◀ Signed bundle (.trcb) ▶"
        assert "Compress" in [row[0] for row in _hub_rows(modal)]


def test_export_root_shows_last_result_only_when_present() -> None:
    from rich.text import Text

    from trace_core.tui.forms import ExportHubModal

    assert [row.label for row in ExportHubModal()._rows_for("root")] == [
        "Export bundle",
        "Decrypt sealed bundle",
        "Verify bundle",
    ]
    assert ExportHubModal(last_result=Text("receipt"))._rows_for("root")[-1].label == "Last result"


async def test_export_filters_group_expert_fields(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import ListView

    from trace_core.tui.forms import ExportHubModal

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        modal = ExportHubModal()
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 0
        await pilot.press("enter")
        await pilot.pause()
        view.index = 6
        await pilot.press("enter")
        await pilot.pause()
        rows = _hub_rows(modal)
        assert [row[0] for row in rows] == [
            "Action",
            "Actor",
            "Since (ISO 8601)",
            "Until (ISO 8601)",
            "Expert range",
            "Clear all filters",
        ]
        assert rows[-1][2], "clear is disabled with no filters"
        view.index = 4
        await pilot.press("enter")
        await pilot.pause()
        assert [row[0] for row in _hub_rows(modal)] == ["Device serial", "From seq", "To seq"]


async def test_passphrase_modal_inline_error_and_reveal(session_manager: DatabaseSessionManager) -> None:
    from textual.widgets import Checkbox, Input, Static

    from trace_core.tui.forms import TextInputModal

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        modal = TextInputModal("Set passphrase", required=True, password=True, confirm=True)
        app.push_screen(modal)
        await pilot.pause()
        first = modal.query_one("#text-input", Input)
        assert first.password
        assert [row.size.height for row in modal.query(".text-input-row")] == [1, 1]
        assert first.size.height == 1
        await pilot.press("enter")
        await pilot.pause()
        assert _text(modal.query_one("#text-error", Static)) == "A value is required."
        first.value = "secret"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert _text(modal.query_one("#text-error", Static)) == "Passphrases do not match."
        modal.query_one("#reveal", Checkbox).value = True
        await pilot.pause()
        assert not first.password
        assert not modal.query_one("#text-confirm", Input).password


async def test_clicking_a_switcher_value_changes_it_without_drilling(
    session_manager: DatabaseSessionManager,
) -> None:
    from textual.widgets import ListView

    from trace_core.tui.forms import ExportHubModal

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        modal = ExportHubModal()
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 0
        await pilot.press("enter")
        await pilot.pause()
        await pilot.click("#value-1")
        await pilot.pause()
        assert _hub_rows(modal)[1][1] == "◀ JSON Lines (.jsonl) ▶"
        assert _hub_rows(modal)[0][0] == "Profile", "the click must not drill into the Format submenu"


def test_export_legacy_format_is_only_offered_for_audit_full() -> None:
    from trace_core.tui.forms import ExportHubModal

    modal = ExportHubModal()
    assert "legacy" in [row.key for row in modal._rows_for("format")]
    modal._profile = "case-dossier"
    assert "legacy" not in [row.key for row in modal._rows_for("format")]


@pytest.mark.parametrize(("compress", "attach"), [(False, False), (True, False), (False, True), (True, True)])
async def test_export_create_shows_the_service_receipt(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch, compress: bool, attach: bool
) -> None:
    from pathlib import Path

    from textual.widgets import ListView

    from trace_core.bundles import service as bundle_service
    from trace_core.bundles.receipt import BundleReceipt
    from trace_core.bundles.service import ExportRequest
    from trace_core.tui.forms import ExportHubModal

    receipt = BundleReceipt(
        path=Path("exports/audit-full.trcb"),
        profile="audit-full",
        format="bundle",
        filters=None,
        records={"audit_event": 3, "system": 1},
        attachments=(),
        first_seq=1,
        last_seq=3,
        tip_seq=3,
        sha256="a" * 64,
        key_id="key-7",
        sealed=False,
        kdf_iterations=None,
        elapsed_seconds=0.25,
    )
    calls: list[tuple[DatabaseSessionManager, ExportRequest]] = []

    def fake_export(manager: DatabaseSessionManager, request: ExportRequest) -> BundleReceipt:
        calls.append((manager, request))
        return receipt

    monkeypatch.setattr(bundle_service, "export_bundle", fake_export)
    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        modal = ExportHubModal(session_manager=session_manager)
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 0
        await pilot.press("enter")
        await pilot.pause()
        for index, enabled in ((3, compress), (4, attach)):
            if enabled:
                view.index = index
                await pilot.press("enter")
                await pilot.pause()
        view.index = 7
        await pilot.press("enter")
        text = await _export_detail(pilot, modal, "Elapsed")
        assert calls == [(session_manager, ExportRequest(gzip=compress, include_artifacts=attach))]
        assert "audit-full.trcb" in text
        assert "4 (audit_event 3, system 1)" in text
        assert "key-7" in text
        assert "a" * 64 in text, "the full hash is shown"
        assert "0.25 s" in text
        copied: list[str] = []
        monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
        await pilot.press("c")
        assert copied == [str(receipt.path)]


async def test_export_verify_failure_is_rendered_in_detail(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import ListView

    from trace_core.bundles import service as bundle_service
    from trace_core.bundles.receipt import BundleVerdict
    from trace_core.tui.forms import ExportHubModal

    entries = [{"name": "ledger.trcb", "size": 100, "sealed": False, "modified": "2026-01-01T00:00:00Z"}]
    monkeypatch.setattr(bundle_service, "list_bundles", lambda: entries)
    monkeypatch.setattr(
        bundle_service,
        "verify_bundle",
        lambda path, passphrase=None: BundleVerdict(
            ok=False,
            profile="audit-full",
            subset=False,
            records_checked=3,
            first_problem="chain mismatch at seq 3",
        ),
    )
    notices: list[tuple[str, dict]] = []

    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append((message, kwargs)))
        modal = ExportHubModal()
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 2
        await pilot.press("enter")
        await pilot.pause()
        view.index = 0
        await pilot.press("enter")
        text = await _export_detail(pilot, modal, "Problem")
        assert "✗ Verification failed" in text
        assert "chain mismatch at seq 3" in text
        assert "Signing key" not in text, "empty technical rows are hidden"
        assert not [notice for notice in notices if notice[1].get("severity") == "error"]


async def test_export_open_list_empty_state(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import ListView

    from trace_core.bundles import service as bundle_service
    from trace_core.tui.forms import ExportHubModal

    monkeypatch.setattr(bundle_service, "list_bundles", lambda: [])
    app = TraceApp(session_manager)
    async with app.run_test(size=(120, 32)) as pilot:
        modal = ExportHubModal()
        app.push_screen(modal)
        await pilot.pause()
        view = modal.query_one("#palette-list", ListView)
        view.index = 1
        await pilot.press("enter")
        await pilot.pause()
        rows = _hub_rows(modal)
        assert rows == [("No sealed bundles. Create one with Export bundle.", "", True)]


def test_raw_modal_pretty_prints_json_and_keeps_other_text() -> None:
    from trace_core.tui.forms import _pretty_json

    assert _pretty_json('{"a":1,"b":{"c":2}}') == '{\n  "a": 1,\n  "b": {\n    "c": 2\n  }\n}'
    assert _pretty_json("not json") == "not json"


def test_audit_hint_points_to_commands_and_only_bound_keys() -> None:
    from textual.binding import Binding

    from trace_core.tui.app import TAB_HINTS
    from trace_core.tui.screens.audit import AuditView

    hint = TAB_HINTS["audit"]
    assert ("Ctrl+P", "Commands") in hint
    bound = {str(b.key) for b in AuditView.BINDINGS if isinstance(b, Binding)} | {"q", "r", "enter"}
    advertised = {key for key, _ in hint if len(key) == 1 and key.isalpha()}
    assert not advertised - bound, f"hint advertises unbound keys: {advertised - bound}"


async def test_repaint_selection_does_not_swallow_unexpected_failures(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import DataTable

    from trace_core.tui.widgets import repaint_selection

    app = TraceApp(session_manager)
    async with app.run_test(size=(110, 30)):
        table: DataTable = DataTable()
        table.add_column("A")
        table.add_row("one")

        def _boom(self: DataTable, coordinate: object, value: object, **kwargs: object) -> None:
            raise RuntimeError("bug")

        monkeypatch.setattr(DataTable, "update_cell_at", _boom)
        with pytest.raises(RuntimeError, match="bug"):
            repaint_selection(table, None, 0, lambda index, selected: ["x"])


async def test_repaint_selection_skips_a_stale_coordinate(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.coordinate import Coordinate
    from textual.widgets import DataTable

    from trace_core.tui.widgets import repaint_selection

    attempted: list[Coordinate] = []
    original = DataTable.update_cell_at

    def _record(self: DataTable, coordinate: Coordinate, value: object, *, update_width: bool = False) -> None:
        attempted.append(coordinate)
        original(self, coordinate, value, update_width=update_width)

    app = TraceApp(session_manager)
    async with app.run_test(size=(110, 30)):
        table: DataTable = DataTable()
        table.add_column("A")
        table.add_row("one")
        monkeypatch.setattr(DataTable, "update_cell_at", _record)
        repaint_selection(table, None, 0, lambda index, selected: ["two", "three"])
        assert table.get_cell_at(Coordinate(0, 0)) == "two"
        assert [coordinate.column for coordinate in attempted] == [0]


async def test_the_cases_dossier_self_check_heading_is_not_a_ledger_verdict(
    seeded_manager: DatabaseSessionManager,
) -> None:
    from textual.widgets import Static

    app = TraceApp(seeded_manager)
    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        dossier = _text(app.query_one("#case-dossier", Static))

    assert "SELF-CHECK" in dossier, dossier
    assert "INTEGRITY" not in dossier, dossier


async def test_the_audit_detail_self_check_heading_matches_the_row_scope(
    session_manager: DatabaseSessionManager,
) -> None:
    async with _audit_tab_with_one_event(session_manager) as (app, pilot):
        detail = await _audit_detail(app, pilot)

    assert "INTEGRITY VERIFICATION" in detail, detail
    assert "SELF-CHECK" not in detail, detail


async def test_an_error_toast_with_sqlalchemy_text_does_not_crash_the_console(
    seeded_manager: DatabaseSessionManager,
) -> None:
    app = TraceApp(seeded_manager)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.notify(
            "(psycopg.errors.RaiseException) audit_chain_state only moves forward "
            "[SQL: UPDATE audit_chain_state SET last_seq=%(last_seq)s::INTEGER]"
        )
        await pilot.pause()
        notes = list(app._notifications)
        assert any("only moves forward" in n.message for n in notes), notes
        assert all(n.markup is False for n in notes), notes


async def test_copy_to_clipboard_notifies_text_copied(
    seeded_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = TraceApp(seeded_manager)
    async with app.run_test():
        notices: list[tuple[str, dict]] = []
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append((message, kwargs)))
        app.copy_to_clipboard("2026-CR-0001")
        assert app.clipboard == "2026-CR-0001"
        assert notices == [("Text copied !!", {"timeout": 2})]
        app.copy_to_clipboard("")
        assert notices == [("Text copied !!", {"timeout": 2})]
