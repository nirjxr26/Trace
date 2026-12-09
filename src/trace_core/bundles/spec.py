"""Bundle container constants: magic, version, section caps and field names."""

from typing import Final

MAGIC: Final = b"TRCB"
CONTAINER_VERSION: Final = 2
SPEC: Final = "trace-bundle"
SEAL_AAD: Final = b"trace-bundle-sealed"

HEADER_MAX_BYTES: Final = 1024 * 1024
MANIFEST_MAX_BYTES: Final = 1024 * 1024
FOOTER_MAX_BYTES: Final = 1024 * 1024
RECORD_MAX_BYTES: Final = 8 * 1024 * 1024
ATTACHMENT_MAX_BYTES: Final = 8 * 1024 * 1024 * 1024

COMPRESSION_NONE: Final = "none"
COMPRESSION_GZIP: Final = "gzip"
COMPRESSIONS: Final = (COMPRESSION_NONE, COMPRESSION_GZIP)

SECTION_HEADER: Final = "header"
SECTION_MANIFEST: Final = "manifest"
SECTION_RECORDS: Final = "records"
SECTION_ATTACHMENTS: Final = "attachments"
SECTION_FOOTER: Final = "footer"

HEADER_FIELDS: Final = (
    "spec",
    "container_version",
    "profile",
    "profile_version",
    "created_at",
    "tool_version",
    "captured_at",
    "ledger_tip",
    "filters",
    "subset",
    "compression",
    "manifest_sha256",
    "key_id",
    "signature",
)
MANIFEST_FIELDS: Final = (
    "profile",
    "profile_version",
    "records",
    "attachments",
    "subset",
    "filters",
    "app_version",
    "created_at",
)
FOOTER_FIELDS: Final = (
    "records",
    "attachments",
    "records_sha256",
    "first_seq",
    "last_seq",
    "last_chain",
    "key_id",
    "signature",
)
SIGNATURE_FIELDS: Final = ("key_id", "signature")
RECORD_RESERVED_FIELDS: Final = ("kind", "v")
