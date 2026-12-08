import json
import sys
from pathlib import Path

sys.path.insert(0, "src")

from trace_core.updates.manifest import ManifestArtifact, ReleaseManifest, load_manifest_dict
from trace_core.updates.trust import KEY_PREFIX
from trace_core.updates.verifier import safe_filename_or_exit


def _artifact_paths(manifest: ReleaseManifest, cwd: Path) -> list[tuple[Path, ManifestArtifact]]:
    from trace_core.core.fs import check_contained

    paths: list[tuple[Path, ManifestArtifact]] = []
    for key, artifact in manifest.artifacts.items():
        path = check_contained(Path("dist") / safe_filename_or_exit(artifact.filename), cwd)
        if not path.exists():
            raise SystemExit(f"missing artifact {artifact.filename} for {key}")
        paths.append((path, artifact))
    return paths


def _sync_trusted_keys() -> None:
    """Import the burned-in keys the manifest was signed with.

    The filename is the trust anchor, and nothing else in the pipeline checks it
    against the key's own content: the bundle is assembled with `basename`, so a
    renamed file would ship a key that no install can ever match. Derive the id
    from the key bytes and refuse on mismatch.
    """

    sources = _collect_trust_sources()
    if not sources:
        raise SystemExit("no trust anchors found in release/trusted-keys or trusted-keys.bundle")
    for stem, hexpub in sources:
        _import_trust_source(stem, hexpub)


def _bundle_entries(path: Path, *, strict: bool) -> dict[str, str]:
    if not path.exists():
        return {}
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 2:
            if strict:
                raise SystemExit(f"malformed trusted-keys.bundle line: {line!r}")
            continue
        entries[parts[0]] = parts[1]
    return entries


def _collect_trust_sources() -> list[tuple[str, str]]:
    sources = [
        (pub.stem, pub.read_text(encoding="utf-8").strip()) for pub in Path("release/trusted-keys").glob("*.pub")
    ]
    sources.extend(_bundle_entries(Path("trusted-keys.bundle"), strict=False).items())
    return sources


def _import_trust_source(stem: str, hexpub: str) -> None:
    from trace_core.updates.signing import key_id_for_pubkey
    from trace_core.updates.trust import trust_root

    raw = bytes.fromhex(hexpub)
    derived = key_id_for_pubkey(raw)
    if derived.removeprefix(KEY_PREFIX) != stem:
        raise SystemExit(f"trust anchor {stem!r} does not match its own key content: key derives {derived!r}")
    # revoked/ is runtime-only; source-of-truth keys that were revoked must not be re-trusted.
    if (trust_root() / "revoked" / stem).exists():
        return
    dest = trust_root() / f"{stem}.pub"
    dest.parent.mkdir(parents=True, exist_ok=True)
    from trace_core.core.fs import atomic_write_lines

    atomic_write_lines(dest, [hexpub], mode=0o600)


def _verify_trust_bundle(manifest: ReleaseManifest, cwd: Path) -> None:
    """The published bundle must contain the key the manifest was signed with.

    Without this the release cannot be verified on a clean machine, because the
    trust store starts empty and `load_release_pubkey` finds nothing.
    """
    from trace_core.core.fs import check_contained
    from trace_core.updates.signing import key_id_for_pubkey

    bundle = check_contained(Path("trusted-keys.bundle"), cwd)
    if not bundle.exists():
        raise SystemExit("missing trusted-keys.bundle; the release must publish its own trust anchor")
    entries = _bundle_entries(bundle, strict=True)
    signing_key_id = manifest.signing_key_id
    stem = signing_key_id.removeprefix(KEY_PREFIX)
    if stem not in entries:
        raise SystemExit(f"bundle does not carry the manifest signing key {signing_key_id!r}")
    raw = bytes.fromhex(entries[stem])
    if key_id_for_pubkey(raw) != signing_key_id:
        raise SystemExit(f"bundle key {stem!r} does not derive {signing_key_id!r}")


def _load_manifest(manifest_path: Path, tag: str) -> ReleaseManifest:
    manifest = load_manifest_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    expected = tag.removeprefix("v")
    if manifest.version != expected:
        raise SystemExit(f"tag/version mismatch: {tag} != {manifest.version}")
    import tomllib

    py_version = tomllib.loads(Path("pyproject.toml").read_bytes().decode())["project"]["version"]
    if py_version != expected:
        raise SystemExit(f"package/version mismatch: {py_version} != {expected}")
    return manifest


def main() -> None:
    from trace_core.core.fs import check_contained

    if len(sys.argv) != 3:
        raise SystemExit("usage: verify_release.py <manifest> <tag>")
    manifest_path, tag = check_contained(Path(sys.argv[1]), Path.cwd()), sys.argv[2]
    manifest = _load_manifest(manifest_path, tag)
    artifacts = _artifact_paths(manifest, Path.cwd())
    _verify_trust_bundle(manifest, Path.cwd())
    _sync_trusted_keys()
    from trace_core.updates.verifier import verify_manifest_signature
    from trace_core.updates.verifier import verify_named_artifact as verify_one_artifact

    verify_manifest_signature(manifest)
    # Selects each artifact by its own manifest key rather than asking the client-side
    # resolver for it, so the update API is not widened for a build-time tool.
    for path, entry in artifacts:
        verify_one_artifact(path, entry)
    print(f"release self-verify passed: {manifest.version} ({len(manifest.artifacts)} artifacts, signatures ok)")


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        print(f"release self-verify FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
