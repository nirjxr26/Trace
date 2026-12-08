from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import typer

from trace_core.core.cli.error_handler import capture_cli_errors
from trace_core.core.cli.output import OUTPUT_HELP, SKIP_CONFIRM_HELP
from trace_core.core.ui.renderers import console, render_output, safe_text
from trace_core.updates.manifest import ManifestArtifact, ReleaseManifest
from trace_core.updates.renderers import UpdateProgressDisplay

update_app = typer.Typer(name="update", help="Check and install updates.")
MANIFEST_PATH_HELP = "Manifest URL or path (default: configured TRACE_UPDATE_MANIFEST)"
ARTIFACT_PATH_HELP = "Artifact file (default: auto-download from manifest)"


class OutputFormat(StrEnum):
    TABLE = "table"
    JSON = "json"


@dataclass(frozen=True)
class UpdatePlan:
    manifest: ReleaseManifest
    target: str
    current: str
    artifact: ManifestArtifact
    channel: str


def load_update(manifest: str | None, artifact: str | None) -> UpdatePlan:
    from trace_core.core.settings import settings
    from trace_core.updates.checker import load_manifest_auto, pointer_version, resolve_channel
    from trace_core.updates.policy import is_update_available, select_artifact
    from trace_core.updates.verifier import resolve_artifact

    channel = resolve_channel(None)
    m, target = load_manifest_auto(manifest, channel)
    current, pointer_problem = pointer_version()
    if pointer_problem is not None:
        # Without the pointer we cannot tell whether an update is needed. Exiting 0 here
        # told the user they were current when their actual version was unknown, and a
        # fallback value newer than the manifest would have offered a downgrade.
        from trace_core.updates.errors import UpdateError

        raise UpdateError(f"cannot tell which version is installed - {pointer_problem}. Run `trace recovery`.")
    if current is None:
        current = settings.version
    if not is_update_available(current, m):
        # Same wording as the check card: "install" with nothing new is not a failure.
        from trace_core.updates.renderers import render_up_to_date

        render_up_to_date(current, channel)
        raise typer.Exit(0)
    if artifact:
        entry = resolve_artifact(m, Path(artifact))
    else:
        entry = select_artifact(m)
    return UpdatePlan(manifest=m, target=target, current=current, artifact=entry, channel=channel)


def _confirm_install(yes: bool) -> None:
    if yes:
        return
    from rich.prompt import Confirm

    from trace_core.core.cli.args import interactive_terminal
    from trace_core.updates.errors import UpdateError

    if not interactive_terminal():
        raise UpdateError("refusing interactive install without --yes in non-interactive mode")
    if not Confirm.ask("Install update?"):
        console.print("[dim]Install cancelled.[/dim]")
        raise typer.Exit(0)


def _download_and_verify(plan: UpdatePlan, artifact: str | None, display: UpdateProgressDisplay) -> Path:
    from trace_core.updates.checker import ensure_artifact_path
    from trace_core.updates.stages import Stage, StageStatus
    from trace_core.updates.verifier import verify_manifest

    entry = plan.artifact
    display.begin_download(entry.size)
    artifact_path = ensure_artifact_path(
        plan.manifest, artifact, plan.target, on_bytes=lambda n: display.on_bytes(n, entry.size)
    )
    display.on_stage(Stage.DOWNLOAD, StageStatus.DONE)
    display.on_stage(Stage.VERIFY, StageStatus.ACTIVE)
    verify_manifest(plan.manifest, artifact_path)
    display.on_stage(Stage.VERIFY, StageStatus.DONE)
    return artifact_path


@update_app.command("check")
def update_check(
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help=OUTPUT_HELP),
) -> None:
    with capture_cli_errors("Update Check"):
        from trace_core.updates.checker import cached_check, resolve_channel, resolve_manifest_target
        from trace_core.updates.renderers import render_check_card

        channel = resolve_channel(None)
        target = resolve_manifest_target(None)
        payload = cached_check(target, channel)
        render_output(output.value, payload, lambda: render_check_card(payload, channel))


@update_app.command("install")
def update_install(
    manifest: str | None = typer.Option(None, "--manifest", help=MANIFEST_PATH_HELP),
    artifact: str | None = typer.Option(None, "--artifact", help=ARTIFACT_PATH_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help=SKIP_CONFIRM_HELP),
    bypass_minimum: bool = typer.Option(
        False, "--bypass-minimum", help="Override minimum-supported-version with audit"
    ),
) -> None:
    with capture_cli_errors("Update Install"):
        import uuid

        from trace_core.updates.lifecycle import UpdateLifecycle
        from trace_core.updates.policy import minimum_bypass_note

        plan = load_update(manifest, artifact)
        display = UpdateProgressDisplay(
            current=plan.current,
            target=plan.manifest.version,
            product=plan.manifest.product,
        )
        display.begin_update()
        if bypass_minimum:
            bypass_note = minimum_bypass_note(plan.current, plan.manifest)
            if bypass_note:
                console.print(f"[yellow]Override: {safe_text(bypass_note)}[/yellow]")
        _confirm_install(yes)
        try:
            artifact_path = _download_and_verify(plan, artifact, display)
            dto = UpdateLifecycle(str(uuid.uuid4())).run(
                plan.manifest,
                artifact_path,
                channel=plan.channel,
                allow_minimum_bypass=bypass_minimum,
            )
            display.finish(dto, plan.current)
        finally:
            display.close()
