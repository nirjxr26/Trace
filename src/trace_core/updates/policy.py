import platform as _platform
import sys
from dataclasses import dataclass

from packaging.version import Version

from trace_core.updates.domain import UpdateChannel
from trace_core.updates.manifest import ARCH_ALIASES, PLATFORM_ALIASES, ManifestArtifact, ReleaseManifest


def _parse_version(v: str) -> Version:
    from packaging.version import InvalidVersion

    try:
        return Version(v)
    except InvalidVersion as e:
        raise ValueError(f"invalid version {v!r}") from e


def is_update_available(current: str, manifest: ReleaseManifest) -> bool:
    return _parse_version(manifest.version) > _parse_version(current)


CHANNEL_COMPATIBILITY: dict[UpdateChannel, set[UpdateChannel]] = {
    UpdateChannel.STABLE: {UpdateChannel.STABLE},
    UpdateChannel.BETA: {UpdateChannel.STABLE, UpdateChannel.BETA},
}


@dataclass(frozen=True)
class InstallVerdict:
    ok: bool
    reason: str | None
    bypass_note: str | None = None


def _bypass_note(current: str, manifest: ReleaseManifest) -> str | None:
    minimum = manifest.minimum_supported_version
    if minimum and _parse_version(current) < _parse_version(minimum):
        return f"minimum-supported-version bypassed ({minimum})"
    return None


def is_installable(
    current: str,
    manifest: ReleaseManifest,
    channel: str = "stable",
    forensic_active: bool = False,
    allow_minimum_bypass: bool = False,
) -> InstallVerdict:
    from trace_core.updates.errors import UpdatePolicyBlockedError

    if not UpdateChannel.contains(channel):
        raise UpdatePolicyBlockedError(f"unknown channel {channel!r}")
    if forensic_active:
        return InstallVerdict(False, "forensic operation active")
    current_channel = UpdateChannel(channel)
    if manifest.channel not in CHANNEL_COMPATIBILITY.get(current_channel, {current_channel}):
        return InstallVerdict(False, f"channel {manifest.channel!r} not enabled on {channel}")
    if manifest.minimum_supported_version:
        if _parse_version(current) < _parse_version(manifest.minimum_supported_version):
            if allow_minimum_bypass:
                return InstallVerdict(True, None, _bypass_note(current, manifest))
            return InstallVerdict(False, f"minimum supported version {manifest.minimum_supported_version} not met")
    return InstallVerdict(True, None)


def minimum_bypass_note(current: str, manifest: ReleaseManifest) -> str | None:
    return _bypass_note(current, manifest)


def _detect(raw: str, aliases: dict[str, str]) -> str:
    from trace_core.core.domain import strip_controls

    safe = strip_controls(str(raw)).strip()[:32]
    return aliases.get(str(raw).lower(), f"unknown({safe})")


def _current_platform() -> tuple[str, str]:
    system = _detect(sys.platform, PLATFORM_ALIASES)
    machine = _detect(_platform.machine(), ARCH_ALIASES)
    return system, machine


def select_artifact(manifest: ReleaseManifest) -> ManifestArtifact:
    from trace_core.updates.errors import UpdateVerificationError

    if not manifest.artifacts:
        raise UpdateVerificationError("manifest has no artifacts")
    if len(manifest.artifacts) == 1:
        only = next(iter(manifest.artifacts.values()))
        if only.platform is None and only.arch is None:
            return only
        system, machine = _current_platform()
        if only.platform == system and only.arch == machine:
            return only
        raise UpdateVerificationError(f"single artifact targets {only.platform}-{only.arch}, not {system}-{machine}")
    system, machine = _current_platform()
    matches = [a for a in manifest.artifacts.values() if a.platform == system and a.arch == machine]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        universal = [a for a in manifest.artifacts.values() if a.platform is None and a.arch is None]
        if len(universal) == 1:
            return universal[0]
    raise UpdateVerificationError(f"no unambiguous artifact for {system}-{machine}")
