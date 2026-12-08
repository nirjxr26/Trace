import hashlib
from pathlib import Path

from trace_core.updates.errors import UpdateVerificationError
from trace_core.updates.manifest import ManifestArtifact, ReleaseManifest
from trace_core.updates.signing import verify_artifact_signature, verify_manifest_signature


def is_safe_filename(name: str) -> bool:
    """Single source for artifact filename safety. Shared by verifier/updater/release tooling."""
    return (
        bool(name)
        and name != "."
        and ":" not in name
        and "\x00" not in name
        and "/" not in name
        and "\\" not in name
        and ".." not in name
    )


def assert_safe_filename(name: str) -> str:
    if not is_safe_filename(name):
        raise UpdateVerificationError("unsafe artifact filename")
    return name


def safe_filename_or_exit(name: str) -> str:
    """Release-script variant: a refused filename becomes a clean non-zero exit.

    The name is not echoed back. It came from an untrusted manifest, and a traversal
    payload reprinted on stderr is exactly the string an operator would paste into a bug
    report. The refusal is a trust failure, so it exits 11 like every other one.
    """
    from trace_core.core.cli.exit_codes import EXIT_VERIFY_FAILED

    try:
        return assert_safe_filename(name)
    except UpdateVerificationError:
        print("refusing unsafe artifact filename: the manifest names a path outside the download directory")
        raise SystemExit(EXIT_VERIFY_FAILED) from None


def verify_artifact_content(path: Path, artifact: ManifestArtifact) -> None:
    assert_safe_filename(artifact.filename)
    size = path.stat().st_size
    if size != artifact.size:
        raise UpdateVerificationError(f"size mismatch: {size} != {artifact.size}")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != artifact.sha256:
        raise UpdateVerificationError(f"sha256 mismatch: {digest} != {artifact.sha256}")
    verify_artifact_signature(data, artifact.signature, artifact.signing_key_id)


def verify_named_artifact(path: Path, artifact: ManifestArtifact) -> None:
    if path.name != artifact.filename:
        raise UpdateVerificationError(f"filename mismatch: {path.name} != {artifact.filename}")
    verify_artifact_content(path, artifact)


def resolve_artifact(manifest: ReleaseManifest, artifact_path: Path) -> ManifestArtifact:
    from trace_core.updates.policy import select_artifact

    # Explicit file wins over auto-select: a multi-artifact manifest (e.g. wheel
    # + sdist, both untagged) is ambiguous for select_artifact by design, but the
    # operator already named the file. Wrong file still fails filename/size/hash.
    matches = [a for a in manifest.artifacts.values() if a.filename == artifact_path.name]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise UpdateVerificationError(f"duplicate filename {artifact_path.name!r} in manifest")
    return select_artifact(manifest)


def verify_manifest(manifest: ReleaseManifest, artifact_path: Path) -> None:
    verify_manifest_signature(manifest)
    verify_named_artifact(artifact_path, resolve_artifact(manifest, artifact_path))
