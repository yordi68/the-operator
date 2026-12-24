"""Fake Sim Hours world MCP server fixture and Sim Hours test client helpers.

The fake world speaks the same raw streamable-HTTP JSON-RPC subset that
``WorldMCPTransport`` uses (initialize, tools/list, tools/call) and checks the
``Authorization: Bearer <token>`` header.  Tool names default to the
UNVERIFIED guesses in ``world_mapping`` so the integration tests exercise the
whole front door; each test can also pass an explicit tool subset.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from standardwebhooks import Webhook

from operator_agent.simhours_mcp.world_mapping import WORLD_TOOL_DEFAULTS

WORLD_TOKEN = "world-secret-operator-token"
WEBHOOK_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


class FakeWorldState:
    """Mutable state recorded by the fake world MCP server."""

    def __init__(
        self,
        *,
        tools: list[str] | None = None,
        prospects: list[dict[str, Any]] | None = None,
        token: str = WORLD_TOKEN,
        clock: Any | None = None,
        send_mail_error: bool = False,
    ) -> None:
        self.tools = (
            list(WORLD_TOOL_DEFAULTS.values()) if tools is None else list(tools)
        )
        self.prospects = list(prospects) if prospects is not None else []
        self.token = token
        self.clock = clock
        self.send_mail_error = send_mail_error
        self.lock = threading.RLock()
        self.requests: list[dict[str, Any]] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.effects: dict[str, dict[str, dict[str, Any]]] = {}
        self.counter = 0
        self.auth_failures = 0

    def _now(self) -> datetime:
        if self.clock is not None:
            try:
                return self.clock.now()
            except Exception:  # noqa: BLE001
                pass
        return datetime.now(timezone.utc)

    def _ref(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter:06d}"

    def calls_for(self, tool: str) -> list[dict[str, Any]]:
        return [call for call in self.tool_calls if call["name"] == tool]

    def requests_for(self, method: str) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["method"] == method]

    def _mutate(self, tool: str, key: str, record: dict[str, Any], prefix: str) -> dict[str, Any]:
        bucket = self.effects.setdefault(tool, {})
        existing = bucket.get(key)
        if existing is not None:
            return {**existing, "duplicate": True}
        now = self._now().isoformat()
        stored = {
            **record,
            "provider_ref": self._ref(prefix),
            "idempotency_key": key,
            "accepted_at": now,
        }
        bucket[key] = stored
        return {**stored, "duplicate": False}

    def handle_call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.tool_calls.append({"name": name, "arguments": dict(arguments)})
        if name == "list_prospects":
            return {"prospects": self.prospects}
        if name == "send_mail":
            if self.send_mail_error:
                raise RuntimeError("world mail backend exploded")
            key = str(arguments.get("idempotency_key") or "")
            return self._mutate(
                name,
                key,
                {
                    "to": arguments.get("to"),
                    "contact_id": arguments.get("contact_id"),
                    "subject": arguments.get("subject"),
                    "body": arguments.get("body"),
                    "action_type": arguments.get("action_type"),
                    "operation_id": arguments.get("operation_id"),
                },
                "mail",
            )
        if name == "get_sent_mail":
            key = str(arguments.get("idempotency_key") or "")
            with self.lock:
                record = self.effects.get("send_mail", {}).get(key)
            if record is None:
                return {"found": False}
            return {"found": True, **record}
        if name == "book_call":
            key = str(arguments.get("idempotency_key") or "")
            return self._mutate(
                name,
                key,
                {
                    "slot": arguments.get("slot"),
                    "status": "confirmed",
                    "contact_id": arguments.get("contact_id"),
                },
                "booking",
            )
        if name == "get_booking":
            key = str(arguments.get("idempotency_key") or "")
            with self.lock:
                record = self.effects.get("book_call", {}).get(key)
            if record is None:
                return {"found": False}
            return {"found": True, **record}
        if name == "list_available_slots":
            base = self._now() + timedelta(days=1)
            return {
                "slots": [
                    {"slot": (base + timedelta(hours=2 * i)).isoformat()}
                    for i in range(3)
                ]
            }
        if name == "update_pipeline":
            key = str(arguments.get("idempotency_key") or "")
            return self._mutate(
                name,
                key,
                {
                    "opportunity_id": arguments.get("opportunity_id"),
                    "stage": arguments.get("stage"),
                    "outcome": arguments.get("outcome"),
                    "reason": arguments.get("reason"),
                    "projected_at": self._now().isoformat(),
                },
                "pipeline",
            )
        if name == "get_pipeline_update":
            key = str(arguments.get("idempotency_key") or "")
            with self.lock:
                record = self.effects.get("update_pipeline", {}).get(key)
            if record is None:
                return {"found": False}
            return {"found": True, **record}
        if name == "notify_owner":
            key = str(arguments.get("idempotency_key") or "")
            return self._mutate(
                name,
                key,
                {
                    "kind": arguments.get("kind"),
                    "title": arguments.get("title"),
                    "body": arguments.get("body"),
                    "notified_at": self._now().isoformat(),
                },
                "notification",
            )
        if name == "get_owner_notification":
            key = str(arguments.get("idempotency_key") or "")
            with self.lock:
                record = self.effects.get("notify_owner", {}).get(key)
            if record is None:
                return {"found": False}
            return {"found": True, **record}
        if name == "ask_stakeholder":
            key = str(arguments.get("idempotency_key") or "")
            return self._mutate(
                name,
                key,
                {
                    "stakeholder_id": arguments.get("stakeholder_id"),
                    "topic": arguments.get("topic"),
                    "question": arguments.get("question"),
                    "asked_at": self._now().isoformat(),
                },
                "question",
            )
        if name == "get_stakeholder_question":
            key = str(arguments.get("idempotency_key") or "")
            with self.lock:
                record = self.effects.get("ask_stakeholder", {}).get(key)
            if record is None:
                return {"found": False}
            return {"found": True, **record}
        if name == "submit_order":
            key = str(arguments.get("order_id") or "")
            return self._mutate(
                name,
                key,
                {
                    "order_id": arguments.get("order_id"),
                    "status": "accepted",
                    "reviewer": "fake-world-reviewer",
                    "detail": "accepted by fake world",
                },
                "order",
            )
        if name == "get_order":
            key = str(arguments.get("order_id") or "")
            with self.lock:
                record = self.effects.get("submit_order", {}).get(key)
            if record is None:
                return {"found": False}
            return {"found": True, **record}
        raise KeyError(name)


def _handler_for(state: FakeWorldState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, status: int, payload: Any | None) -> None:
            body = b"" if payload is None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                message = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                self._send(400, {"error": "invalid_json"})
                return
            auth = self.headers.get("Authorization")
            if auth != f"Bearer {state.token}":
                with state.lock:
                    state.auth_failures += 1
                    state.requests.append(
                        {"method": message.get("method"), "auth": auth, "rejected": True}
                    )
                self._send(401, {"error": "unauthorized"})
                return
            method = message.get("method")
            request_id = message.get("id")
            with state.lock:
                state.requests.append({"method": method, "auth": auth})
            if request_id is None:
                self._send(202, None)
                return
            if method == "initialize":
                self._send(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "fake-simhours-world", "version": "0.1.0"},
                        },
                    },
                )
                return
            if method == "tools/list":
                self._send(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "tools": [
                                {
                                    "name": name,
                                    "description": f"fake world tool {name}",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                                for name in state.tools
                            ]
                        },
                    },
                )
                return
            if method == "tools/call":
                params = message.get("params") or {}
                name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                if name not in state.tools:
                    self._send(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {"code": -32602, "message": f"unknown tool {name}"},
                        },
                    )
                    return
                try:
                    payload = state.handle_call(name, arguments)
                except Exception as exc:  # noqa: BLE001 - simulate tool failure
                    self._send(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {
                                "content": [{"type": "text", "text": str(exc)}],
                                "isError": True,
                            },
                        },
                    )
                    return
                self._send(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [
                                {"type": "text", "text": json.dumps(payload, sort_keys=True)}
                            ],
                            "structuredContent": payload,
                            "isError": False,
                        },
                    },
                )
                return
            self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"unknown method {method}"},
                },
            )

    return Handler


@pytest.fixture
def fake_world():
    """Factory fixture starting one or more fake world MCP servers on localhost."""
    started: list[tuple[ThreadingHTTPServer, threading.Thread]] = []

    def start(**kwargs: Any) -> SimpleNamespace:
        state = FakeWorldState(**kwargs)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(state))
        thread = threading.Thread(
            target=server.serve_forever,
            name="fake-simhours-world",
            daemon=True,
        )
        thread.start()
        started.append((server, thread))
        host, port = server.server_address
        return SimpleNamespace(
            url=f"http://{host}:{port}/mcp",
            state=state,
            server=server,
            token=state.token,
        )

    yield start

    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _payload_of(response):
    """Extract the structured tool result from an MCP JSON-RPC response."""
    data = response.json()
    result = data.get("result") or {}
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content") or []
    if content and isinstance(content[0], dict):
        try:
            return json.loads(content[0].get("text") or "")
        except ValueError:
            return {"text": content[0].get("text")}
    return result


def mcp_call(
    client,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    secret: str | None = None,
    webhook_id: str | None = None,
    timestamp: datetime | None = None,
    signature: str | None = None,
    omit_headers: bool = False,
    request_id: int = 1,
):
    """Act as Sim Hours: one signed (or unsigned) MCP tools/call request."""
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    if secret and not omit_headers:
        mid = webhook_id or f"wh-{uuid.uuid4().hex}"
        ts = timestamp or datetime.now(timezone.utc)
        headers["webhook-id"] = mid
        headers["webhook-timestamp"] = str(int(ts.timestamp()))
        headers["webhook-signature"] = (
            signature if signature is not None else Webhook(secret).sign(mid, ts, body)
        )
    return client.post("/mcp", content=body, headers=headers)


def mcp_jsonrpc(
    client,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    secret: str | None = None,
    webhook_id: str | None = None,
):
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        separators=(",", ":"),
    ).encode("utf-8")
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    if secret:
        mid = webhook_id or f"wh-{uuid.uuid4().hex}"
        ts = datetime.now(timezone.utc)
        headers["webhook-id"] = mid
        headers["webhook-timestamp"] = str(int(ts.timestamp()))
        headers["webhook-signature"] = Webhook(secret).sign(mid, ts, body)
    return client.post("/mcp", content=body, headers=headers)


@pytest.fixture
def mcp_helpers():
    return SimpleNamespace(call=mcp_call, rpc=mcp_jsonrpc, payload=_payload_of)
