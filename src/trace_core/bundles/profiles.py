"""Bundle profile catalog."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    version: int
    record_kinds: tuple[str, ...]
    subset: bool = False
    verifiable: bool = True


PROFILES: dict[str, Profile] = {
    "audit-full": Profile(
        name="audit-full",
        version=1,
        record_kinds=("system", "audit_event"),
        verifiable=True,
    ),
    "audit-extract": Profile(
        name="audit-extract",
        version=1,
        record_kinds=("system", "audit_event"),
        subset=True,
        verifiable=True,
    ),
    "case-dossier": Profile(
        name="case-dossier",
        version=1,
        record_kinds=("system", "case", "case_device", "imaging_operation", "imaging_manifest", "audit_event"),
    ),
    "device-export": Profile(
        name="device-export",
        version=1,
        record_kinds=("system", "device_observation", "device_link"),
    ),
    "imaging-export": Profile(
        name="imaging-export",
        version=1,
        record_kinds=("system", "imaging_operation", "imaging_manifest"),
    ),
}
