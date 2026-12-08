from pathlib import Path

import pytest
from harness import ClientHarness  # type: ignore[import-not-found]

from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.operators import bootstrap_current_operator
from trace_core.mcp.server import build_server


@pytest.fixture
def mcp_manager(tmp_path: Path) -> DatabaseSessionManager:
    manager = DatabaseSessionManager(f"sqlite:///{tmp_path / 'trace-mcp.db'}")
    manager.init_schema()
    bootstrap_current_operator(manager)
    return manager


@pytest.fixture
def mcp_client(mcp_manager: DatabaseSessionManager) -> ClientHarness:
    return ClientHarness(build_server(mcp_manager))
