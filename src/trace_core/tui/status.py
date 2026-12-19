"""Palette-triggered system status popup with in-place detail views."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import ListItem, ListView, Static

from trace_core.core.ui.renderers import sanitize_terminal
from trace_core.tui.forms import _BaseModal
from trace_core.tui.palette import PALETTE_CSS, PALETTE_LIST_SELECTOR, PALETTE_TITLE_CSS
from trace_core.tui.theme import DOT_BAD, DOT_OK

if TYPE_CHECKING:
    from trace_core.audit.dto import VerifyResultDto
    from trace_core.core.database.health import DbSnapshot
    from trace_core.core.database.session import DatabaseSessionManager

MAX_ERROR_DETAIL = 500
STATUS_DETAIL_SELECTOR = "#status-detail"
CHECKING = "Checking…"
CHECKING_UPDATES = "Checking for updates…"
_DETAIL_DELAY = 0.4

STATUS_ROWS: tuple[tuple[str, str, bool], ...] = (
    ("row-database", "Migrate DB", True),
    ("row-updates", "Check updates", False),
    ("row-system", "System status", False),
    ("row-integrity", "Audit integrity", True),
)
_ROW_IDS = tuple(row_id for row_id, _, _ in STATUS_ROWS)


class _StatusFacts(NamedTuple):
    snapshot: Any
    healthy: bool
    verification: Any


def _cached_target(cached: dict[str, Any] | None) -> str:
    return sanitize_terminal(str((cached or {}).get("target") or ""))


class StatusModal(_BaseModal, ModalScreen[None]):
    """Read-only status rows. Updates and System status drill in place."""

    CSS = (
        PALETTE_CSS
        + PALETTE_TITLE_CSS
        + """
    StatusModal { align: center middle; }
    #status-detail { height: auto; color: $muted; padding-left: 1; display: none; }
    StatusModal #palette-box { width: 48; }
    .cmd-value { width: auto; max-width: 32; text-align: right; color: $muted; }
    """
    )

    BINDINGS = [
        Binding("escape", "back_or_cancel", "Back"),
        Binding("down", "list_down", "Next", priority=True),
        Binding("up", "list_up", "Prev", priority=True),
    ]

    def __init__(self, session_manager: DatabaseSessionManager | None = None) -> None:
        super().__init__()
        self._manager = session_manager
        self._detail: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="palette-box"):
            with Horizontal(id="palette-head"):
                yield Static("Settings", id="status-title")
                yield Static("esc", id="palette-esc")
            with ListView(id="palette-list"):
                for row_id, label, disabled in STATUS_ROWS:
                    yield ListItem(
                        Horizontal(
                            Static(label, classes="cmd-label"),
                            Static(CHECKING, classes="cmd-value"),
                            classes="cmd-columns",
                        ),
                        id=row_id,
                        disabled=disabled,
                    )
            yield Static("", id="status-detail")

    async def on_mount(self) -> None:
        from trace_core.updates.checker import peek_cached_update

        self._set_value("row-integrity", CHECKING)
        self._set_value("row-system", CHECKING)
        try:
            cached = peek_cached_update()
        except Exception as exc:
            self._set_value("row-updates", self._bad(f"Check failed · {_detail(exc)}"))
        else:
            self._set_value("row-updates", self._update_label(cached))
        self.app.run_worker(self._load_all(), name="status-all")

    def _set_value(self, row_id: str, value: str | Text) -> None:
        from textual.css.query import NoMatches

        if row_id not in _ROW_IDS:
            raise ValueError(f"unknown status row: {row_id}")
        try:
            self.query_one(f"#{row_id} .cmd-value", Static).update(value)
        except NoMatches:
            self.log.warning(f"status row not mounted: {row_id}")

    @staticmethod
    def _update_label(cached: dict[str, Any] | None) -> str | Text:
        if cached is None:
            return "Not checked"
        target = _cached_target(cached)
        if target:
            if cached.get("installable", True):
                return f"Available {target}"
            return f"Available {target} · blocked"
        return "Up to date"

    @staticmethod
    def _bad(message: str) -> Text:
        return Text(message, style=DOT_BAD)

    @staticmethod
    def _good(message: str) -> Text:
        return Text(message, style=DOT_OK)

    def _collect_status(self) -> _StatusFacts:
        from trace_core.audit.service import AuditService
        from trace_core.core.database.health import fetch_db_snapshot

        snapshot = fetch_db_snapshot(self._manager)
        result = AuditService(self._manager).verify()
        healthy, _ = health_rows(self._manager, snapshot=snapshot, verification=result)
        return _StatusFacts(snapshot, healthy, result)

    async def _load_all(self) -> None:
        try:
            facts = await asyncio.to_thread(self._collect_status)
        except Exception as exc:
            message = self._bad(f"Check failed · {_detail(exc)}")
            for row_id in ("row-database", "row-system", "row-integrity"):
                self.call_later(self._set_value, row_id, message)
            return
        result = facts.verification
        mismatch = result.first_mismatch_seq if not result.is_valid else None
        database = (
            self._good("Connected") if facts.snapshot.healthy else self._bad(f"Unreachable · {facts.snapshot.message}")
        )
        system = self._good("Healthy") if facts.healthy else self._bad("Unhealthy")
        if result.is_valid:
            integrity = self._good("Valid") if result.events_verified else Text("Empty", style="muted")
        elif mismatch is not None:
            integrity = self._bad(f"Mismatch · seq {mismatch}")
        else:
            integrity = self._bad("Mismatch")
        rows = (("row-database", database), ("row-system", system), ("row-integrity", integrity))
        for row_id, value in rows:
            self.call_later(self._set_value, row_id, value)

    @on(ListView.Selected, PALETTE_LIST_SELECTOR)
    def _selected(self, event: ListView.Selected) -> None:
        if event.item is None:
            return
        if event.item.id == "row-updates":
            self._open_detail("updates", "Update", CHECKING_UPDATES)
            self.app.run_worker(self._load_updates(), name="status-updates")
        elif event.item.id == "row-system":
            self._open_detail("system", "System status", CHECKING)
            self.app.run_worker(self._load_health(), name="status-health")

    def _open_detail(self, name: str, title: str, detail: str) -> None:
        self._detail = name
        self.query_one("#status-title", Static).update(title)
        self.query_one(PALETTE_LIST_SELECTOR, ListView).display = False
        target = self.query_one(STATUS_DETAIL_SELECTOR, Static)
        target.update(detail)
        target.display = True

    def action_back_or_cancel(self) -> None:
        if self._detail is None:
            self.dismiss(None)
            return
        self._detail = None
        self.query_one("#status-title", Static).update("Settings")
        self.query_one(STATUS_DETAIL_SELECTOR, Static).display = False
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        view.display = True
        view.focus()

    def action_list_down(self) -> None:
        if self._detail is None:
            self.query_one(PALETTE_LIST_SELECTOR, ListView).action_cursor_down()

    def action_list_up(self) -> None:
        if self._detail is None:
            self.query_one(PALETTE_LIST_SELECTOR, ListView).action_cursor_up()

    def _update_detail(self, value: str | Text) -> None:
        if self._detail is not None:
            self.query_one(STATUS_DETAIL_SELECTOR, Static).update(value)

    async def _load_updates(self) -> None:
        from trace_core.updates.checker import peek_cached_update

        await asyncio.sleep(_DETAIL_DELAY)
        try:
            payload = peek_cached_update()
        except Exception as exc:
            self.call_later(self._update_detail, self._bad(f"Check failed · {_detail(exc)}"))
            return
        target = _cached_target(payload)
        if payload is None:
            detail: str | Text = Text("Not checked. Run `trace update check`.", style="muted")
        elif target and payload.get("installable", True):
            detail = f"Update available to {target}\nInstall with: trace update install"
        elif target:
            detail = f"Update {target} available\nBlocked: {payload.get('block_reason') or 'not installable'}"
        else:
            detail = self._good("✓ System is up to date")
        self.call_later(self._update_detail, detail)

    async def _load_health(self) -> None:
        try:
            _, rows = await asyncio.to_thread(health_rows, self._manager)
        except Exception as exc:
            self.call_later(self._update_detail, self._bad(f"Check failed · {_detail(exc)}"))
            return
        body = Text()
        for name, _, passed in rows:
            body.append(f"{name:<37}")
            body.append("PASS" if passed else "FAIL", style=DOT_OK if passed else DOT_BAD)
            body.append("\n")
        self.call_later(self._update_detail, body)


def health_rows(
    manager: DatabaseSessionManager | None,
    *,
    snapshot: DbSnapshot | None = None,
    verification: VerifyResultDto | None = None,
) -> tuple[bool, list[tuple[str, str, bool]]]:
    from trace_core.core.cli.doctor import (
        _ledger_check,
        _ledger_row,
        _protection_check,
        _python_check,
        _signing_key_check,
        _storage_check,
    )
    from trace_core.core.database.health import fetch_db_snapshot
    from trace_core.core.database.session import db_manager

    manager = manager or db_manager

    current = snapshot if snapshot is not None else fetch_db_snapshot(manager)

    def database_rows() -> list[tuple[str, str, bool]]:
        rows = [("Database", sanitize_terminal(current.message)[:MAX_ERROR_DETAIL], current.healthy)]
        if current.healthy:
            pending = len(current.pending)
            rows.append(("Migrations", f"{pending} pending" if pending else "up to date", pending == 0))
        else:
            rows.append(("Migrations", "skipped", True))
        return rows

    checks: tuple[tuple[str, Callable[[], list[tuple[str, str, bool]]]], ...] = (
        ("Python", lambda: [_python_check()]),
        ("Signing Key", lambda: [_signing_key_check()]),
        ("Database", database_rows),
        (
            "Records",
            lambda: [_ledger_row(verification) if verification is not None else _ledger_check(manager)],
        ),
        ("Records Protected", lambda: [_protection_check(manager)]),
        ("Storage", lambda: [_storage_check(probe=False)]),
    )
    rows: list[tuple[str, str, bool]] = []
    for label, check in checks:
        try:
            rows.extend(check())
        except Exception as exc:
            rows.append((label, _detail(exc), False))
    return all(passed for _, _, passed in rows), rows


def _detail(exc: Exception) -> str:
    return sanitize_terminal(str(exc))[:MAX_ERROR_DETAIL]
