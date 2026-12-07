import json

APPLIED_PREFIX = "TRACE_APPLIED="


def main() -> None:
    from trace_core.core.database.migrations import apply_migrations, verify_migration_checksums
    from trace_core.core.database.session import db_manager

    applied = apply_migrations(db_manager.engine)
    verify_migration_checksums(db_manager.engine)
    print(APPLIED_PREFIX + json.dumps(applied))


if __name__ == "__main__":
    main()
