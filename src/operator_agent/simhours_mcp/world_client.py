"""World MCP transport and WorldClient port.

The Sim Hours world is an MCP server over streamable HTTP.  This module speaks
the small subset of JSON-RPC needed for ``initialize``, ``tools/list`` and
``tools/call`` using raw HTTP so the synchronous service code can call it
without an async event loop.

Tool names come from a configurable map (``SIMHOURS_WORLD_TOOLS_JSON``).  The
defaults are UNVERIFIED guesses documented in ``world_mapping``.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

from ..adapters.errors import (
    AdapterRejected,
    AdapterUnavailable,
    AmbiguousEffectError,
    LookupIndeterminate,
    LookupUnavailable,
)
from ..contracts.common import TraceKind
from .world_mapping import MUTATING_TOOL_KEYS, resolve_tool_map

# Sim Hours answers 400 to newer versions.
LATEST_PROTOCOL_VERSION = "2025-06-18"


class WorldRpcError(Exception):
    """JSON-RPC level error returned by the world MCP server."""

    def __init__(self, code: Any, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _parse_sse_for_id(text: str, request_id: int | None) -> Any:
    """Extract the JSON-RPC payload for ``request_id`` from an SSE body."""
    data_lines: list[str] = []
    candidates: list[Any] = []
    for line in text.splitlines() + [""]:
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
            continue
        if line.strip() == "" and data_lines:
            raw = "\n".join(data_lines)
            data_lines = []
            try:
                candidates.append(json.loads(raw))
            except ValueError:
                continue
    if request_id is None:
        return None
    for item in candidates:
        messages = item if isinstance(item, list) else [item]
        for message in messages:
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
    # Some servers send one response without echoing an id in SSE fixtures.
    for item in candidates:
        messages = item if isinstance(item, list) else [item]
        for message in messages:
            if isinstance(message, dict) and ("result" in message or "error" in message):
                return message
    return None


class WorldMCPTransport:
    """Minimal streamable-HTTP MCP client (initialize, tools/list, tools/call)."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not url or not url.startswith(("http://", "https://")):
            raise AdapterRejected("world_mcp_url_invalid")
        if not token:
            raise AdapterRejected("world_operator_token_missing")
        self.url = url
        self._token = token
        self._timeout = float(timeout)
        self._client = httpx.Client(
            timeout=httpx.Timeout(self._timeout),
            transport=transport,
            follow_redirects=False,
        )
        self._lock = threading.RLock()
        self._initialized = False
        self._protocol_version = LATEST_PROTOCOL_VERSION
        self._session_id: str | None = None
        self._request_id = 0
        self.initialize_result: dict[str, Any] = {}

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "operator-agent/0.1",
        }
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _post(self, payload: dict[str, Any], *, mode: str) -> Any:
        """POST one JSON-RPC message and return the matching response object."""
        request_id = payload.get("id")
        try:
            response = self._client.post(
                self.url,
                json=payload,
                headers=self._headers(),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if mode == "lookup":
                raise LookupUnavailable(f"world_connect_failed:{type(exc).__name__}") from exc
            raise AdapterUnavailable(f"world_connect_failed:{type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            if mode == "lookup":
                raise LookupIndeterminate(f"world_lookup_transport_error:{type(exc).__name__}") from exc
            if mode == "mutation":
                raise AmbiguousEffectError(
                    f"world_response_lost_after_send:{type(exc).__name__}"
                ) from exc
            raise AdapterUnavailable(f"world_transport_error:{type(exc).__name__}") from exc
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self._session_id = session_id
        status = response.status_code
        if request_id is None:
            # Notifications: accept 2xx; auth failures still surface.
            if status in (401, 403):
                raise AdapterRejected(f"world_auth_failed:{status}")
            return None
        if status in (401, 403):
            raise AdapterRejected(f"world_auth_failed:{status}")
        if status == 404:
            if mode == "lookup":
                return None
            raise AdapterUnavailable("world_endpoint_not_found")
        if status in (400, 409, 422):
            detail = (response.text or "")[:240].replace("\n", " ")
            raise AdapterRejected(f"world_rejected_{status}:{detail}")
        if status == 429:
            raise AdapterUnavailable("world_rate_limited")
        if not (200 <= status < 300):
            if mode == "mutation" and status >= 500:
                raise AmbiguousEffectError(f"world_http_{status}_after_send")
            if mode == "lookup":
                raise LookupUnavailable(f"world_lookup_http_{status}")
            raise AdapterUnavailable(f"world_http_{status}")
        if not response.content:
            return None
        content_type = (response.headers.get("content-type") or "").lower()
        try:
            if "text/event-stream" in content_type:
                message = _parse_sse_for_id(response.text, request_id)
            else:
                parsed = response.json()
                if isinstance(parsed, list):
                    message = next(
                        (
                            item
                            for item in parsed
                            if isinstance(item, dict) and item.get("id") == request_id
                        ),
                        None,
                    )
                else:
                    message = parsed
        except ValueError as exc:
            if mode == "mutation":
                raise AmbiguousEffectError("world_invalid_json_after_accept") from exc
            if mode == "lookup":
                raise LookupIndeterminate("world_invalid_json_lookup") from exc
            raise AdapterUnavailable("world_invalid_json") from exc
        if not isinstance(message, dict):
            if mode == "mutation":
                raise AmbiguousEffectError("world_missing_rpc_response_after_send")
            raise AdapterUnavailable("world_missing_rpc_response")
        if "error" in message:
            error = message.get("error") or {}
            raise WorldRpcError(error.get("code"), str(error.get("message") or "rpc_error"))
        return message.get("result")

    def _next_id(self) -> int:
        with self._lock:
            self._request_id += 1
            return self._request_id

    def ensure_initialized(self) -> None:
        with self._lock:
            if self._initialized:
                return
            request_id = self._request_id + 1
            result = self._post(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": LATEST_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "operator-agent", "version": "1.0.0"},
                    },
                },
                mode="read",
            )
            self._request_id = request_id
            if isinstance(result, dict):
                self.initialize_result = result
                negotiated = result.get("protocolVersion")
                if isinstance(negotiated, str) and negotiated:
                    self._protocol_version = negotiated
            # Some stateless servers accept notifications/initialized; ignore
            # failures so a missing notification handler does not block calls.
            try:
                self._post(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    mode="read",
                )
            except Exception:  # noqa: BLE001
                pass
            self._initialized = True

    def list_tools(self) -> list[dict[str, Any]]:
        self.ensure_initialized()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            params: dict[str, Any] = {}
            if cursor:
                params["cursor"] = cursor
            result = self._post(
                {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "tools/list",
                    "params": params,
                },
                mode="read",
            )
            if not isinstance(result, dict):
                break
            page = result.get("tools") or []
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, dict))
            next_cursor = result.get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any], *, mode: str) -> Any:
        self.ensure_initialized()
        result = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            mode=mode,
        )
        return result if result is not None else {}


class WorldClient:
    """Logical port over the world MCP tools with a name map and write gate.

    Adapters call logical keys (``mail_send``, ``calendar_book`` ...).  The
    client resolves the real tool name from ``SIMHOURS_WORLD_TOOLS_JSON`` /
    defaults, verifies the tool exists in the learned ``tools/list`` snapshot,
    blocks mutating calls when the stop gate is active, and records missing
    tools / failures in the operator trace.
    """

    def __init__(
        self,
        *,
        tool_map: Mapping[str, str] | None = None,
        trace_callback: Callable[[TraceKind | str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.tool_map = resolve_tool_map(tool_map)
        self.trace_callback = trace_callback
        self.transport: WorldMCPTransport | None = None
        self.known_tools: dict[str, dict[str, Any]] = {}
        self.tools_listed = False
        self._write_blocked = False
        self.stop_check: Callable[[], bool] | None = None
        self._lock = threading.RLock()

    def bind(
        self,
        transport: WorldMCPTransport | None,
        tools: list[dict[str, Any]] | None,
    ) -> None:
        with self._lock:
            self.transport = transport
            self.known_tools = {
                str(tool.get("name")): tool
                for tool in (tools or [])
                if isinstance(tool, dict) and tool.get("name")
            }
            self.tools_listed = transport is not None and tools is not None

    def block_writes(self) -> None:
        self._write_blocked = True

    def unblock_writes(self) -> None:
        self._write_blocked = False

    @property
    def write_blocked(self) -> bool:
        """Whether mutating world calls are blocked.

        When a stop check is installed, reading the gate re-evaluates it so a
        resume clears a hard block set by stop without a restart.
        """
        if self._write_blocked and self.stop_check is not None:
            try:
                self.stop_check()
            except Exception:  # noqa: BLE001 - gate stays closed if check fails
                pass
        return self._write_blocked

    @write_blocked.setter
    def write_blocked(self, value: bool) -> None:
        self._write_blocked = bool(value)

    def set_stop_check(self, fn: Callable[[], bool] | None) -> None:
        self.stop_check = fn

    def _trace(self, event: str, **data: Any) -> None:
        if self.trace_callback is None:
            return
        try:
            self.trace_callback(
                TraceKind.ERROR if event.endswith("_error") or "unavailable" in event else TraceKind.TOOL_CALL,
                {"event": event, **data},
            )
        except Exception:  # noqa: BLE001 - tracing must never break a call
            pass

    def resolved_tool_name(self, key: str) -> str | None:
        return self.tool_map.get(key)

    def tool_available(self, key: str) -> bool:
        name = self.tool_map.get(key)
        if not name:
            return False
        return name in self.known_tools

    def _require(self, key: str) -> str:
        name = self.tool_map.get(key)
        if not name:
            self._trace("world_tool_unavailable", key=key, reason="unmapped")
            raise AdapterUnavailable(f"world_tool_unmapped:{key}")
        if self.transport is None:
            self._trace("world_tool_unavailable", key=key, tool=name, reason="world_session_not_started")
            raise AdapterUnavailable(f"world_session_not_started:{key}")
        if not self.tools_listed or name not in self.known_tools:
            self._trace(
                "world_tool_unavailable",
                key=key,
                tool=name,
                reason="absent_from_tools_list",
            )
            raise AdapterUnavailable(f"world_tool_absent:{key}:{name}")
        return name

    def call(self, key: str, arguments: dict[str, Any], *, purpose: str | None = None) -> Any:
        """Call a world tool by logical key.

        ``purpose`` overrides the mutation/lookup classification
        (``mutation``, ``lookup``, ``read``); by default mutating keys are
        classified from ``MUTATING_TOOL_KEYS``.
        """
        mode = purpose or ("mutation" if key in MUTATING_TOOL_KEYS else "read")
        if mode == "mutation":
            blocked = self.write_blocked
            if not blocked and self.stop_check is not None:
                blocked = bool(self.stop_check())
            if blocked:
                self._trace(
                    "world_write_blocked_by_stop",
                    key=key,
                    tool=self.tool_map.get(key),
                    purpose=purpose,
                )
                raise AdapterRejected("world_write_blocked_by_stop")
        name = self._require(key)
        assert self.transport is not None
        try:
            result = self.transport.call_tool(name, arguments, mode=mode)
        except WorldRpcError as exc:
            self._trace(
                "world_tool_rpc_error",
                key=key,
                tool=name,
                code=exc.code,
                message=exc.message[:200],
            )
            raise AdapterRejected(f"world_rpc_error:{exc.code}:{exc.message[:160]}") from exc
        except (AdapterRejected, AdapterUnavailable, AmbiguousEffectError, LookupUnavailable, LookupIndeterminate):
            raise
        except Exception as exc:  # noqa: BLE001
            self._trace(
                "world_tool_call_error",
                key=key,
                tool=name,
                error_type=type(exc).__name__,
            )
            if mode == "mutation":
                raise AmbiguousEffectError(f"world_call_error:{type(exc).__name__}") from exc
            if mode == "lookup":
                raise LookupIndeterminate(f"world_lookup_error:{type(exc).__name__}") from exc
            raise AdapterUnavailable(f"world_call_error:{type(exc).__name__}") from exc
        return result


def save_tools_snapshot(
    artifact_dir: Path,
    run_id: str,
    mcp_url: str,
    tools: list[dict[str, Any]],
) -> Path:
    """Persist learned world tool names + input schemas (never the token)."""
    safe_run = re.sub(r"[^A-Za-z0-9._-]", "_", run_id) or "run"
    target_dir = Path(artifact_dir) / "simhours"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"world-tools-{safe_run}.json"
    snapshot = {
        "run_id": run_id,
        "mcp_url": mcp_url,
        "learned_at": datetime.now(timezone.utc).isoformat(),
        "tools": [
            {
                "name": tool.get("name"),
                "description": tool.get("description"),
                "input_schema": tool.get("inputSchema")
                if tool.get("inputSchema") is not None
                else tool.get("input_schema"),
            }
            for tool in tools
            if isinstance(tool, dict)
        ],
    }
    target.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")
    return target
