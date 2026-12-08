import asyncio
from typing import Any


class ClientHarness:
    def __init__(self, server: Any) -> None:
        self.server = server

    def _call(self, method: str, *args: Any) -> Any:
        async def run() -> Any:
            from mcp import Client

            async with Client(self.server) as client:
                return await getattr(client, method)(*args)

        return asyncio.run(run())

    def list_tools(self) -> list[Any]:
        return list(self._call("list_tools").tools)

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return self._call("call_tool", name, arguments or {})
