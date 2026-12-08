from pathlib import Path

from trace_core.core.database.session import DatabaseSessionManager


def _manager(tmp_path: Path) -> DatabaseSessionManager:
    manager = DatabaseSessionManager(f"sqlite:///{(tmp_path / 'cases.sqlite').as_posix()}")
    manager.init_schema()
    return manager
