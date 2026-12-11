"""Safe, structured MCP tool failures.

The MCP SDK hides the text of any exception that is not a ``ToolError``: the client only sees
``Error executing tool <name>``. That made every anticipated refusal (no validated semantic
profile, invalid ``as_of``, source outage, ...) indistinguishable from a crash. This module maps
an exception to a small, safe JSON payload that the model can act on. Server logs retain only safe
failure metadata and the same ``correlation_id``; exception messages and tracebacks are omitted
because they may contain credentials.

Only exception classes whose message is authored by this code base may contribute text, and even
that text is redacted and bounded. Transport, audit and unknown errors never leak their message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import asdict, dataclass
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.shared.exceptions import MCPError

from .analytics_balance import AnalyticsBalanceDenied, AnalyticsBalanceError
from .audit import AuditUnavailable, current_request_correlation_id
from .capability_client import CapabilityObserverUnavailable
from .compatibility import CapabilityUnsupported, MetadataDriftUnacknowledged
from .semantic import SemanticProfileUnavailable

logger = logging.getLogger(__name__)

_MAX_SAFE_TEXT = 240
_REDACTIONS = (
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <redacted>"),
    (re.compile(r"(?i)(password|passwd|secret|token|apikey|api_key)\s*[=:]\s*\S+"), r"\1=<redacted>"),
    (re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+"), "<url>"),
    (re.compile(r"\b[A-Za-z]:[\\/][^\s\"']*"), "<path>"),
    (re.compile(r"(?<![\w-])/(?:[\w.-]+/)+[\w.-]*"), "<path>"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "<hex>"),
)


@dataclass(frozen=True)
class ToolFailure:
    code: str
    category: str
    retryable: bool
    safe_message: str


def redact(text: str) -> str:
    """Remove credentials, URLs, filesystem paths and long hex strings; bound the length."""
    cleaned = " ".join(str(text).split())
    for pattern, replacement in _REDACTIONS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > _MAX_SAFE_TEXT:
        cleaned = cleaned[: _MAX_SAFE_TEXT - 1] + "…"
    return cleaned


def classify(exc: BaseException) -> ToolFailure:
    """Map an exception to a safe failure description (never raises, never echoes unknown text)."""
    if isinstance(exc, SemanticProfileUnavailable):
        return ToolFailure(
            getattr(exc, "code", "SEMANTIC_PROFILE_UNVALIDATED"), "capability", False,
            redact(exc) if str(exc) else "No validated semantic profile exists for this source/company.",
        )
    if isinstance(exc, MetadataDriftUnacknowledged):
        return ToolFailure(
            "METADATA_DRIFT_UNACKNOWLEDGED", "capability", False,
            "The source metadata changed and an administrator has not acknowledged it yet.",
        )
    if isinstance(exc, CapabilityUnsupported):
        return ToolFailure(
            getattr(exc, "code", "CAPABILITY_UNSUPPORTED"), "capability", False,
            redact(exc) if str(exc) else "The source does not support this operation.",
        )
    if isinstance(exc, AnalyticsBalanceDenied):
        return ToolFailure(
            exc.code, "capability", False,
            f"The analytics balance route was refused before any data call ({exc.code}).",
        )
    if isinstance(exc, AnalyticsBalanceError):
        # The code is a fixed machine string; the 1C response content is never echoed.
        return ToolFailure(
            exc.code, "source_response", False,
            f"The source response failed validation ({exc.code}); no figures were returned.",
        )
    if isinstance(exc, PermissionError):
        # Deliberately text-free: the reason (unknown source vs. no grant vs. other company) must not leak.
        return ToolFailure("ACCESS_DENIED", "authorization", False,
                           "The caller is not authorized for this source, company or operation.")
    if isinstance(exc, AuditUnavailable):
        return ToolFailure("AUDIT_UNAVAILABLE", "dependency", True,
                           "The audit trail is temporarily unavailable; the call was refused.")
    if isinstance(exc, CapabilityObserverUnavailable):
        # Only a transient cause (timeout, connection, observer 5xx/429) is retryable. A retry asks
        # for a new observation; an abandoned refresh may still leave one unused observation record.
        if getattr(exc, "transient", False) is True:
            return ToolFailure("CAPABILITY_OBSERVER_UNAVAILABLE", "dependency", True,
                               "The capability check of the 1C source did not complete in time. "
                               "Retry after a short wait.")
        return ToolFailure("CAPABILITY_OBSERVER_REJECTED", "dependency", False,
                           "The capability check of the 1C source was refused or returned an "
                           "invalid answer. Quote the correlation_id to the operator.")
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return ToolFailure("SOURCE_TIMEOUT", "dependency", True,
                           "The 1C source did not answer in time. Retry, or narrow the period.")
    if type(exc).__name__ in {"OneCTransportError", "ODataSidecarError", "RSVBridgeUnavailable",
                              "ComBridgeError", "ConnectError", "ReadTimeout", "ConnectTimeout"}:
        return ToolFailure("SOURCE_UNAVAILABLE", "dependency", True,
                           "The 1C source could not be reached or returned an error.")
    if isinstance(exc, ValueError):
        # ValueError text may include caller-controlled values that are not recognized by
        # the redaction patterns. Keep the public message fixed and non-sensitive.
        return ToolFailure("INVALID_ARGUMENT", "validation", False, "Invalid argument.")
    return ToolFailure("INTERNAL_ERROR", "internal", False,
                       "The operation failed unexpectedly. Quote the correlation_id to the operator.")


def build_payload(tool: str, arguments: dict[str, Any] | None, failure: ToolFailure) -> dict[str, Any]:
    correlation = current_request_correlation_id()
    return {
        "error": {
            **asdict(failure),
            "tool": tool,
            # Request identifiers are caller-controlled and may themselves contain secrets.
            "source_id": None,
            "operation": tool,
            "correlation_id": str(correlation) if correlation else None,
        }
    }


class StructuredToolError(UnexpectedToolError):
    """A crash or refusal whose client-visible text is the safe structured JSON payload.

    It subclasses ``UnexpectedToolError`` on purpose: callers and tests that already treat a failed
    semantic call as ``UnexpectedToolError`` keep working, while the SDK returns ``str(exc)`` (the
    JSON payload) as the tool result text instead of the opaque ``Error executing tool <name>``.
    """


def to_tool_error(tool: str, arguments: dict[str, Any] | None, exc: BaseException) -> ToolError:
    """Build a safe client-visible error and keep credential-bearing details out of logs."""
    original = exc.__cause__ if isinstance(exc.__cause__, Exception) else exc
    failure = classify(original)
    payload = build_payload(tool, arguments, failure)
    log = logger.error if failure.category == "internal" else logger.info
    if failure.category == "internal":
        # Tracebacks include exception messages, which can contain a credential returned by an
        # upstream provider. Keep only the exception class and correlation ID in the server log.
        logger.error(
            "tool %s failed code=%s category=%s correlation_id=%s exception_type=%s",
            tool, failure.code, failure.category, payload["error"]["correlation_id"],
            type(original).__name__,
        )
    else:
        log("tool %s failed code=%s category=%s correlation_id=%s",
            tool, failure.code, failure.category, payload["error"]["correlation_id"])
    return StructuredToolError(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


class StructuredErrorMCPServer(MCPServer):
    """MCPServer whose tool failures reach the client as safe structured payloads."""

    def configure_structured_error_tools(self, tool_names: set[str] | frozenset[str]) -> None:
        configured = frozenset(tool_names)
        registered = {tool.name for tool in self._tool_manager.list_tools()}
        if configured - registered:
            raise RuntimeError("Structured error tool inventory is not registered")
        self._structured_error_tool_names = configured

    async def call_tool(self, name, arguments, context=None):  # type: ignore[override]
        try:
            return await super().call_tool(name, arguments, context)
        except MCPError:
            raise
        except UnexpectedToolError as exc:
            # Only crashes are re-mapped. SDK refusals (unknown tool, schema validation) and a
            # deliberately raised ToolError already carry a safe message and pass through untouched.
            if not isinstance(exc.__cause__, Exception):
                raise
            safe_error = to_tool_error(name, arguments, exc)
            configured = getattr(self, "_structured_error_tool_names", None)
            if configured is not None and name not in configured:
                # Preserve the generic R1 wire contract without exposing the original
                # cause/traceback to the SDK's outer logger.
                raise UnexpectedToolError(f"Error executing tool {name}") from None
            raise safe_error from None
