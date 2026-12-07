from mcp.server import MCPServer

from trace_core.mcp.constants import (
    TOOL_AUDIT_LIST,
    TOOL_AUDIT_VERIFY,
    TOOL_CASE_GET,
    TOOL_DEVICE_HISTORY,
    TOOL_DEVICE_LINKS,
    TOOL_DEVICE_OBSERVED,
)


def register(server: MCPServer) -> None:
    @server.prompt(
        "case_triage",
        description="Summarize a case using read-only MCP tools before any state change.",
    )
    def case_triage(case_number: str) -> str:
        return (
            f"Review case {case_number}. Use {TOOL_CASE_GET} for the current state, "
            f"{TOOL_AUDIT_LIST} for the five newest events, and {TOOL_DEVICE_LINKS} for linked devices. "
            "Report state, lead examiner, recent activity, and linked devices. "
            "Do not call write or destructive tools."
        )

    @server.prompt(
        "audit_integrity_report",
        description="Summarize ledger verification for a case without mutating anything.",
    )
    def audit_integrity_report(case_number: str) -> str:
        return (
            f"Check the audit ledger for case {case_number}. Use {TOOL_AUDIT_VERIFY} once, "
            f"then {TOOL_AUDIT_LIST} with detail=summary and limit=20. "
            "Report whether the chain is intact and list the newest events. "
            "Do not export, rotate keys, or change case state."
        )

    @server.prompt(
        "device_intake_checklist",
        description="Read-only checklist for a device before any acquisition decision.",
    )
    def device_intake_checklist(serial: str) -> str:
        return (
            f"Review device {serial}. Use {TOOL_DEVICE_OBSERVED} for the observed device list and "
            f"{TOOL_DEVICE_HISTORY} with serial={serial}. "
            "Report the newest observation, prior observations, and whether a write-protection verdict exists. "
            "If the verdict is absent or UNKNOWN, state that human confirmation is required. "
            "Do not request hardware access or acquisition."
        )
