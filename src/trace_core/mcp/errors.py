from collections.abc import Callable
from typing import Any, Final

from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import DBAPIError, OperationalError

from trace_core.core.domain import DomainError
from trace_core.core.errors import (
    AuditTamperError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    StateTransitionError,
    TraceError,
    ValidationError,
)
from trace_core.devices.domain import DeviceEnumerationError, DeviceError
from trace_core.mcp.formatting import format_tool_text
from trace_core.updates.errors import UpdateError, UpdateInProgressError, UpdateNotAvailableError


class ToolFailure(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def envelope(code: str, message: str, correlation_id: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "retryable": retryable,
        "correlation_id": correlation_id,
    }


def _pydantic_detail(exc: PydanticValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "The tool arguments are invalid."
    first = errors[0]
    field = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
    reason = str(first.get("msg", "")).strip()
    return f"Invalid argument {field}: {reason}" if field else f"Invalid argument: {reason}"


def _safe_message(exc: Exception) -> str:
    if isinstance(exc, PydanticValidationError):
        return _pydantic_detail(exc)
    if isinstance(exc, ValidationError | DomainError):
        return str(exc)
    return "The operation was refused. No further details are available."


def _audit_tamper_message(_exc: Exception) -> str:
    return "Ledger verification failed. Run `trace audit verify` for details on this workstation."


def _db_unavailable_message(_exc: Exception) -> str:
    return "The database could not be reached."


def _internal_message(_exc: Exception) -> str:
    return "An unexpected error occurred."


_Handler = Callable[[Exception, str], dict[str, Any]]


def _rule(code: str, message: Callable[[Exception], str] = str, *, retryable: bool = False) -> _Handler:
    def handle(exc: Exception, correlation_id: str) -> dict[str, Any]:
        return envelope(code, message(exc), correlation_id, retryable=retryable)

    return handle


def _tool_failure(exc: Exception, correlation_id: str) -> dict[str, Any]:
    failure = exc if isinstance(exc, ToolFailure) else ToolFailure("INTERNAL", _internal_message(exc))
    return envelope(failure.code, failure.message, correlation_id, retryable=failure.retryable)


ERROR_RULES: Final[tuple[tuple[tuple[type[BaseException], ...], _Handler], ...]] = (
    ((ToolFailure,), _tool_failure),
    ((AuthorizationError,), _rule("FORBIDDEN")),
    ((NotFoundError,), _rule("NOT_FOUND")),
    ((ConflictError,), _rule("CONFLICT")),
    ((StateTransitionError,), _rule("INVALID_STATE")),
    ((ValidationError, DomainError, PydanticValidationError), _rule("VALIDATION", _safe_message)),
    ((DeviceEnumerationError, DeviceError), _rule("DEVICE_ERROR", retryable=True)),
    ((UpdateInProgressError,), _rule("UPDATE_IN_PROGRESS")),
    ((UpdateNotAvailableError,), _rule("UPDATE_NOT_AVAILABLE")),
    ((UpdateError,), _rule("UPDATE_FAILED", _safe_message)),
    ((AuditTamperError,), _rule("AUDIT_TAMPER", _audit_tamper_message)),
    ((OperationalError, DBAPIError), _rule("DB_UNAVAILABLE", _db_unavailable_message, retryable=True)),
    ((TraceError,), _rule("APPLICATION_ERROR", _safe_message)),
)


def map_error(exc: Exception, correlation_id: str) -> dict[str, Any]:
    for rule_types, handler in ERROR_RULES:
        if isinstance(exc, rule_types):
            return handler(exc, correlation_id)
    return envelope("INTERNAL", _internal_message(exc), correlation_id)


def is_error_exception(exc: Exception) -> bool:
    return not isinstance(exc, UpdateNotAvailableError)


def result(payload: dict[str, Any], *, tool: str | None = None, is_error: bool = False) -> CallToolResult:
    from trace_core.mcp.serialize import encode_payload

    return CallToolResult(
        content=[
            TextContent(
                type="text", text=format_tool_text(tool, payload) if tool else encode_payload(payload, pretty=True)
            )
        ],
        structured_content=payload,
        is_error=is_error,
    )


def failure(exc: Exception, correlation_id: str, *, tool: str | None = None) -> CallToolResult:
    return result(map_error(exc, correlation_id), tool=tool, is_error=is_error_exception(exc))
