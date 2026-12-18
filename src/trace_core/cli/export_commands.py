"""Typer CLI for export bundles."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

import typer
from rich.markup import escape

from trace_core.core.cli.error_handler import capture_cli_errors
from trace_core.core.cli.exit_codes import EXIT_LEDGER_BROKEN
from trace_core.core.cli.output import OUTPUT_HELP, parse_output_format
from trace_core.core.formatting import format_bytes
from trace_core.core.ui.renderers import render_minimalist_table, render_output

if TYPE_CHECKING:
    from trace_core.bundles.receipt import BundleReceipt, BundleVerdict
    from trace_core.bundles.selection import BundleQuery
    from trace_core.core.database.session import DatabaseSessionManager

export_app = typer.Typer(
    name="export",
    help=(
        "Create, list, verify, and decrypt export bundles. "
        "Not available in the interactive shell; use the TUI Export hub or the CLI."
    ),
)


def _manager() -> DatabaseSessionManager:
    from trace_core.core.database.session import db_manager

    return db_manager


def _parse_when(value: str | None, flag: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        from trace_core.core.errors import ValidationError

        raise ValidationError(
            f"Invalid {flag} value '{value}'. Use ISO 8601 with a timezone offset, e.g. 2026-01-31T10:00:00+05:30."
        ) from None


def _query(
    case: str | None,
    action: str | None,
    actor: str | None,
    device: str | None,
    since: str | None,
    until: str | None,
    from_seq: int | None,
    to_seq: int | None,
) -> BundleQuery | None:
    from trace_core.bundles.selection import BundleQuery

    query = BundleQuery(
        case_number=case,
        action=action,
        actor=actor,
        device_serial=device,
        since=_parse_when(since, "--since"),
        until=_parse_when(until, "--until"),
        from_seq=from_seq,
        to_seq=to_seq,
    )
    return query if query.to_dict() else None


def _records_text(records: dict[str, int]) -> str:
    return ", ".join(f"{kind}={count}" for kind, count in sorted(records.items())) or "-"


def _opt(value: object) -> str:
    return "-" if value is None else str(value)


def _filters_text(filters: dict[str, Any] | None) -> str:
    if not filters:
        return "-"
    return ", ".join(f"{key}={value}" for key, value in filters.items())


def _receipt_payload(receipt: BundleReceipt) -> dict[str, Any]:
    return {
        "path": str(receipt.path),
        "profile": receipt.profile,
        "format": receipt.format,
        "filters": receipt.filters,
        "records": receipt.records,
        **({"omitted_artifacts": list(receipt.omitted_artifacts)} if receipt.omitted_artifacts else {}),
        "attachments": [
            {"name": item.name, "media_type": item.media_type, "size": item.size, "sha256": item.sha256}
            for item in receipt.attachments
        ],
        "first_seq": receipt.first_seq,
        "last_seq": receipt.last_seq,
        "tip_seq": receipt.tip_seq,
        "sha256": receipt.sha256,
        "key_id": receipt.key_id,
        "sealed": receipt.sealed,
        "kdf_iterations": receipt.kdf_iterations,
        "elapsed_seconds": round(receipt.elapsed_seconds, 3),
    }


def _print_aligned(rows: list[tuple[str, str]]) -> None:
    from trace_core.core.ui.renderers import console

    width = max(len(key) for key, _ in rows)
    for key, value in rows:
        console.print(f"[dim]{key:<{width}}[/dim]  {escape(value)}")
    console.print("")


def _print_receipt(receipt: BundleReceipt) -> None:
    data = _receipt_payload(receipt)
    rows = [
        ("File", str(data["path"])),
        ("Profile", str(data["profile"])),
        ("Format", str(data["format"])),
        ("Filters", _filters_text(data["filters"])),
        ("Records", _records_text(data["records"])),
        ("Attachments", str(len(data["attachments"]))),
        ("First seq", _opt(data["first_seq"])),
        ("Last seq", _opt(data["last_seq"])),
        ("Tip seq", _opt(data["tip_seq"])),
        ("SHA-256", str(data["sha256"])),
        ("Key ID", _opt(data["key_id"])),
        ("Sealed", "yes" if data["sealed"] else "no"),
        ("KDF iterations", _opt(data["kdf_iterations"])),
        ("Elapsed", f"{data['elapsed_seconds']:.3f}s"),
    ]
    if receipt.omitted_artifacts:
        rows.append(("Omitted artifacts", ", ".join(receipt.omitted_artifacts)))
    _print_aligned(rows)


def _verdict_payload(verdict: BundleVerdict) -> dict[str, Any]:
    return {
        "ok": verdict.ok,
        "profile": verdict.profile,
        "subset": verdict.subset,
        "records_checked": verdict.records_checked,
        "first_problem": verdict.first_problem,
        "key_problem": verdict.key_problem,
        "unknown_kinds": list(verdict.unknown_kinds),
        "attachments_checked": verdict.attachments_checked,
    }


def _print_verdict(verdict: BundleVerdict) -> None:
    data = _verdict_payload(verdict)
    _print_aligned(
        [
            ("Result", "OK" if data["ok"] else "FAILED"),
            ("Profile", _opt(data["profile"])),
            ("Subset", "yes" if data["subset"] else "no"),
            ("Records", str(data["records_checked"])),
            ("Attachments", str(data["attachments_checked"])),
            ("First problem", _opt(data["first_problem"])),
            ("Key problem", _opt(data["key_problem"])),
            ("Unknown kinds", ", ".join(data["unknown_kinds"]) or "-"),
        ]
    )


def _hidden_passphrase() -> str:
    return typer.prompt("Bundle passphrase", hide_input=True)


@export_app.command("create")
def export_create(
    profile: str = typer.Option(
        "audit-full",
        "--profile",
        help="audit-full, audit-extract, case-dossier, device-export, or imaging-export",
    ),
    fmt: str = typer.Option(
        "bundle",
        "--format",
        help="bundle, legacy (audit-full only), jsonl, json, csv, or html",
    ),
    case: str | None = typer.Option(None, "--case", help="Filter by case number"),
    action: str | None = typer.Option(None, "--action", help="Filter by audit action"),
    actor: str | None = typer.Option(None, "--actor", help="Filter by actor"),
    device: str | None = typer.Option(None, "--device", help="Filter by device serial"),
    since: str | None = typer.Option(None, "--since", help="Window start (ISO 8601 with offset)"),
    until: str | None = typer.Option(None, "--until", help="Window end (ISO 8601 with offset)"),
    from_seq: int | None = typer.Option(None, "--from-seq", help="First audit sequence"),
    to_seq: int | None = typer.Option(None, "--to-seq", help="Last audit sequence"),
    encrypt: bool = typer.Option(False, "--encrypt", help="Seal the bundle with a passphrase"),
    gzip: bool = typer.Option(False, "--gzip", help="Compress the record section"),
    include_artifacts: bool = typer.Option(False, "--include-artifacts", help="Embed produced attachments"),
    out: str | None = typer.Option(None, "--out", help="Output path (default: storage exports directory)"),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite an existing output file"),
    output: str = typer.Option("table", "--output", "-o", help=OUTPUT_HELP),
) -> None:
    """Create a bundle or rendered export from the ledger and case records."""
    normalized_format = fmt.lower()
    if normalized_format != "bundle":
        ignored = [
            flag
            for flag, enabled in (
                ("--encrypt", encrypt),
                ("--gzip", gzip),
                ("--include-artifacts", include_artifacts),
            )
            if enabled
        ]
        if ignored:
            raise typer.BadParameter(f"{', '.join(ignored)} require --format bundle.")
    with capture_cli_errors("Export Failed"):
        from trace_core.audit.helpers import check_export_dest, prompt_passphrase
        from trace_core.bundles.service import ExportRequest, _destination, export_bundle

        output_format = parse_output_format(["--output", output])
        request = ExportRequest(
            profile=profile,
            query=_query(case, action, actor, device, since, until, from_seq, to_seq),
            format=fmt,
            encrypt=encrypt,
            gzip=gzip,
            include_artifacts=include_artifacts,
            out=out,
        )
        if request.out is None:
            request = replace(request, out=_destination(request, normalized_format, sealed=encrypt))
        check_export_dest(str(request.out), force)
        if encrypt:
            request = replace(request, passphrase=prompt_passphrase(confirm=True))
        receipt = export_bundle(_manager(), request)
        render_output(output_format, _receipt_payload(receipt), lambda: _print_receipt(receipt))


@export_app.command("list")
def export_list(output: str = typer.Option("table", "--output", "-o", help=OUTPUT_HELP)) -> None:
    """List bundles in the storage exports directory."""
    with capture_cli_errors("Bundle Listing Failed"):
        from trace_core.bundles.service import list_bundles

        output_format = parse_output_format(["--output", output])
        entries = list_bundles()
        render_output(
            output_format,
            entries,
            lambda: render_minimalist_table(
                "Export Bundles",
                [
                    ("Name", {"overflow": "ellipsis"}),
                    ("Size", {"no_wrap": True}),
                    ("Sealed", {"no_wrap": True}),
                    ("Modified", {"no_wrap": True}),
                ],
                [
                    [entry["name"], format_bytes(entry["size"]), "yes" if entry["sealed"] else "no", entry["modified"]]
                    for entry in entries
                ],
                empty_message="No export bundles in storage.",
            ),
        )


@export_app.command("verify")
def export_verify(
    path: str = typer.Argument(..., help="Bundle file to verify"),
    passphrase_prompt: bool = typer.Option(
        False, "--passphrase-prompt", help="Prompt for the bundle passphrase (hidden input)"
    ),
    anchor: str | None = typer.Option(None, "--anchor", help="Anchor JSON file to check the bundle tip against"),
) -> None:
    """Verify a bundle's structure, hashes, signatures, and optional anchor."""
    with capture_cli_errors("Bundle Verification Failed"):
        from trace_core.bundles.service import verify_bundle

        passphrase = _hidden_passphrase() if passphrase_prompt else None
        verdict = verify_bundle(path, passphrase=passphrase, anchor=anchor)
        _print_verdict(verdict)
        if not verdict.ok:
            raise typer.Exit(EXIT_LEDGER_BROKEN)


@export_app.command("decrypt")
def export_decrypt(
    path: str = typer.Argument(..., help="Sealed bundle file"),
    out: str | None = typer.Option(None, "--out", help="Output path (default: sealed name without .sealed)"),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite an existing output file"),
) -> None:
    """Decrypt a sealed bundle with a hidden passphrase prompt."""
    with capture_cli_errors("Bundle Decryption Failed"):
        from trace_core.audit.helpers import prompt_passphrase
        from trace_core.bundles.service import decrypt_bundle

        receipt = decrypt_bundle(path, out=out, passphrase=prompt_passphrase(), force=force)
        _print_receipt(receipt)
