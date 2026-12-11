from typing import Final

TOOL_STATUS: Final = "trace_status"
TOOL_CASE_GET: Final = "trace_case_get"
TOOL_CASE_LIST: Final = "trace_case_list"
TOOL_CASE_CREATE: Final = "trace_case_create"
TOOL_CASE_UPDATE: Final = "trace_case_update"
TOOL_CASE_REVIEW: Final = "trace_case_review"
TOOL_CASE_CLOSE: Final = "trace_case_close"
TOOL_CASE_ARCHIVE: Final = "trace_case_archive"
TOOL_CASE_RESTORE: Final = "trace_case_restore"
TOOL_CASE_PURGE: Final = "trace_case_purge"
TOOL_AUDIT_LIST: Final = "trace_audit_list"
TOOL_AUDIT_GET: Final = "trace_audit_get"
TOOL_AUDIT_VERIFY: Final = "trace_audit_verify"
TOOL_AUDIT_EXPORT: Final = "trace_audit_export"
TOOL_AUDIT_DECRYPT: Final = "trace_audit_decrypt"
TOOL_AUDIT_KEYS_INIT: Final = "trace_audit_keys_init"
TOOL_AUDIT_KEYS_ROTATE: Final = "trace_audit_keys_rotate"
TOOL_AUDIT_KEYS_LIST: Final = "trace_audit_keys_list"
TOOL_EXPORT_CREATE: Final = "trace_export_create"
TOOL_EXPORT_LIST: Final = "trace_export_list"
TOOL_EXPORT_VERIFY: Final = "trace_export_verify"
TOOL_EXPORT_DECRYPT: Final = "trace_export_decrypt"
TOOL_DEVICE_LIST: Final = "trace_device_list"
TOOL_DEVICE_OBSERVED: Final = "trace_device_observed"
TOOL_DEVICE_HISTORY: Final = "trace_device_history"
TOOL_DEVICE_LINKS: Final = "trace_device_links"
TOOL_DEVICE_LINK: Final = "trace_device_link"
TOOL_DEVICE_UNLINK: Final = "trace_device_unlink"
TOOL_UPDATE_INSTALL: Final = "trace_update_install"
TOOL_UNINSTALL: Final = "trace_uninstall"
TOOL_RECOVERY: Final = "trace_recovery"
TOOL_DB_MIGRATE: Final = "trace_db_migrate"

READ: Final = "read"
WRITE: Final = "write"
OVERRIDE: Final = "override"

_TOOL_REGISTRY: Final[dict[str, str]] = {
    TOOL_STATUS: READ,
    TOOL_CASE_GET: READ,
    TOOL_CASE_LIST: READ,
    TOOL_CASE_CREATE: WRITE,
    TOOL_CASE_UPDATE: WRITE,
    TOOL_CASE_REVIEW: WRITE,
    TOOL_CASE_CLOSE: WRITE,
    TOOL_CASE_ARCHIVE: WRITE,
    TOOL_CASE_RESTORE: WRITE,
    TOOL_CASE_PURGE: OVERRIDE,
    TOOL_AUDIT_LIST: READ,
    TOOL_AUDIT_GET: READ,
    TOOL_AUDIT_VERIFY: READ,
    TOOL_AUDIT_EXPORT: OVERRIDE,
    TOOL_AUDIT_DECRYPT: OVERRIDE,
    TOOL_AUDIT_KEYS_INIT: OVERRIDE,
    TOOL_AUDIT_KEYS_ROTATE: OVERRIDE,
    TOOL_AUDIT_KEYS_LIST: READ,
    TOOL_EXPORT_CREATE: OVERRIDE,
    TOOL_EXPORT_LIST: READ,
    TOOL_EXPORT_VERIFY: READ,
    TOOL_EXPORT_DECRYPT: OVERRIDE,
    TOOL_DEVICE_LIST: READ,
    TOOL_DEVICE_OBSERVED: READ,
    TOOL_DEVICE_HISTORY: READ,
    TOOL_DEVICE_LINKS: READ,
    TOOL_DEVICE_LINK: WRITE,
    TOOL_DEVICE_UNLINK: WRITE,
    TOOL_UPDATE_INSTALL: OVERRIDE,
    TOOL_UNINSTALL: OVERRIDE,
    TOOL_RECOVERY: OVERRIDE,
    TOOL_DB_MIGRATE: OVERRIDE,
}

READ_TOOLS: Final[frozenset[str]] = frozenset(name for name, access in _TOOL_REGISTRY.items() if access == READ)
WRITE_TOOLS: Final[frozenset[str]] = frozenset(name for name, access in _TOOL_REGISTRY.items() if access == WRITE)
OVERRIDE_TOOLS: Final[frozenset[str]] = frozenset(name for name, access in _TOOL_REGISTRY.items() if access == OVERRIDE)

ALL_TOOLS: Final[frozenset[str]] = frozenset(_TOOL_REGISTRY)

CONFIRM_UNINSTALL: Final = "UNINSTALL"
CONFIRM_RECOVERY: Final = "RECOVER"
CONFIRM_MIGRATE: Final = "MIGRATE"
CONFIRM_OVERWRITE: Final = "OVERWRITE"
