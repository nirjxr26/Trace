"""Typer CLI commands for database management and migrations."""

from typing import Any

import typer
from rich.text import Text

from trace_core.core.cli.error_handler import capture_cli_errors
from trace_core.core.cli.exit_codes import EXIT_ERROR
from trace_core.core.database.health import fetch_db_snapshot, migration_entries
from trace_core.core.database.migrations import apply_migrations, get_table_names
from trace_core.core.database.session import db_manager
from trace_core.core.ui.renderers import (
    breakpoint_width,
    console,
    create_key_value_grid,
    fit_text,
    format_india_table_time,
    kv_width,
    render_minimalist_table,
    render_success,
    table_padding,
)

db_app = typer.Typer(name="db", help="Database health checks, schema initialization, and migrations.")


def _require_db() -> None:
    """Abort command when the database is unreachable."""
    from trace_core.core.ui.renderers import render_error_card

    snap = fetch_db_snapshot(db_manager)
    if not snap.healthy:
        render_error_card("Cannot Connect to Database", snap.message, "Start PostgreSQL or set TRACE_DATABASE_URL.")
        raise typer.Exit(EXIT_ERROR)


def _applied_cell(applied_at: Any, status: str) -> str:
    if applied_at:
        return format_india_table_time(applied_at)
    return "N/A" if status == "Applied" else "-"


def _migration_table(
    entries: list[tuple], bp: str, term_w: int
) -> tuple[list[tuple[str, dict[str, Any]]], list[list[Any]]]:
    """Migration columns and rows from one spec: XS keeps Ver/Name, wider adds Status/Applied."""
    wide = bp != "XS"
    specs: list[tuple[str, bool, dict[str, Any], Any]] = [
        (
            "Ver",
            True,
            {"style": "bold", "no_wrap": True, "max_width": 5},
            lambda version, *_rest: str(version),
        ),
        (
            "Name",
            True,
            {"overflow": "ellipsis", "max_width": max(16, term_w - 50)},
            lambda _version, name, _status, _applied_at: name,
        ),
        (
            "Status",
            wide,
            {"no_wrap": True, "max_width": 10},
            lambda _version, _name, status, _applied_at: (
                Text("Applied", style="green") if status == "Applied" else Text("Pending", style="yellow")
            ),
        ),
        (
            "Applied",
            wide,
            {"style": "dim", "no_wrap": True, "max_width": 14},
            lambda _version, _name, status, applied_at: _applied_cell(applied_at, status),
        ),
    ]
    columns: list[tuple[str, dict[str, Any]]] = [(header, opts) for header, visible, opts, _ in specs if visible]
    rows = [[cell(*entry) for _, visible, _, cell in specs if visible] for entry in entries]
    return columns, rows


@db_app.command("status")
def db_status() -> None:
    """Check database connection and show migration / table status."""
    with capture_cli_errors("Database Health Check Failed"):
        snap = fetch_db_snapshot(db_manager)
        is_healthy, message, masked_url = snap.healthy, snap.message, snap.masked_url

        # Text with spans, not a markup string: the grid coerces plain strings
        # to literal Text, which used to print raw "[red]...[/red]" brackets.
        status_text = Text()
        status_text.append("Online" if is_healthy else "Offline", style="green" if is_healthy else "red")
        status_text.append(f" ({message})", style="dim")
        bp, term_w = breakpoint_width()
        shown_url = fit_text(masked_url, max(20, term_w - 22)) if bp == "XS" else masked_url
        grid = create_key_value_grid(
            [
                ("Database URL", shown_url),
                ("Connection", status_text),
            ],
            width=kv_width(bp),
            padding=table_padding(bp),
        )
        console.print("")
        console.print("[bold cyan]Trace Database Status[/bold cyan]")
        console.print(grid)

        if not is_healthy:
            raise typer.Exit(EXIT_ERROR)

        # Inspect tables
        tables, applied, pending = snap.tables, snap.applied, snap.pending

        tables_str = ", ".join(tables)
        if bp == "XS":
            tables_str = fit_text(tables_str, max(20, term_w - 12))
        console.print("\n[bold]Tables:[/bold] " + (tables_str or "[dim]None[/dim]"))

        columns, rows = _migration_table(migration_entries(applied, pending), bp, term_w)
        render_minimalist_table(
            "Schema Migrations",
            columns,
            rows,
            empty_message="No migrations recorded.",
        )


@db_app.command("init")
def db_init() -> None:
    """Initialize database schema and apply initial migrations."""
    with capture_cli_errors("Database Initialization Failed"):
        _require_db()
        db_manager.init_schema()
        tables = get_table_names(db_manager.engine)
        render_success("Database schema initialized.")
        console.print(f"[dim]Existing tables: {', '.join(tables)}[/dim]")


@db_app.command("migrate")
def db_migrate() -> None:
    """Apply pending schema migrations."""
    with capture_cli_errors("Database Migration Failed"):
        _require_db()
        applied = apply_migrations(db_manager.engine)
        if applied:
            render_success(f"Applied {len(applied)} migration(s):")
            for name in applied:
                console.print(f"  [green]✓[/green] {name}")
        else:
            console.print("[dim]Up to date. No pending migrations.[/dim]")
