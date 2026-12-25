"""Local sanitized HTTP contract fixture server for Phase 4 transport tests."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from operator_agent.core.clock import DeterministicClock

TEST_API_KEY = "phase4-test-key"


class ContractFixtureState:
    def __init__(self, clock: DeterministicClock) -> None:
        self.clock = clock
        self.lock = threading.RLock()
        self.calls: list[dict[str, Any]] = []
        self.counter = 0
        self.mail: dict[str, dict[str, Any]] = {}
        self.calendar: dict[str, dict[str, Any]] = {}
        self.pipeline: dict[str, dict[str, Any]] = {}
        self.approvals: dict[str, dict[str, Any]] = {}
        self.stakeholders: dict[str, dict[str, Any]] = {}
        self.market_orders: dict[str, dict[str, Any]] = {}
        self.forge_orders: dict[str, dict[str, Any]] = {}
        self.acked_events: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.chat_output: dict[str, Any] = {
            "proposal_kind": "message",
            "action_type": "reply",
            "template_id": "reply_v1",
            "recipient_id": "synthetic-contact",
            "claim_refs": ["forge-c1"],
            "free_text": "Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules.",
            "reason": "http model fixture",
        }
        self.next_status_code: dict[tuple[str, str], int] = {}
        self.fail_after_accept_once: set[str] = set()

    def ref(self, prefix: str) -> str:
        with self.lock:
            self.counter += 1
            return f"{prefix}-{self.counter:06d}"

    def set_order_status(self, channel: str, order_id: str, status: str) -> None:
        with self.lock:
            store = self.market_orders if channel == "simhours_market_v1" else self.forge_orders
            record = store[order_id]
            record["status"] = status
            record["updated_at"] = self.clock.now().isoformat()


def _handler_for(state: ContractFixtureState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {"value": parsed}

        def _handle(self, method: str) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            body = self._body() if method == "POST" else {}
            with state.lock:
                state.calls.append(
                    {
                        "method": method,
                        "path": path,
                        "query": query,
                        "body": body,
                        "authorization": self.headers.get("Authorization"),
                        "idempotency_key": self.headers.get("Idempotency-Key"),
                    }
                )
                forced = state.next_status_code.pop((method, path), None)
            if forced is not None:
                self._send(forced, {"error": f"forced_{forced}"})
                return
            if self.headers.get("Authorization") != f"Bearer {TEST_API_KEY}":
                self._send(401, {"error": "unauthorized"})
                return
            if path == "/v1/clock" and method == "GET":
                self._send(200, {"now": state.clock.now().isoformat()})
                return
            if path == "/v1/contract" and method == "GET":
                self._send(
                    200,
                    {
                        "service": "simhours-operator-fixture",
                        "contract": "local-sanitized-v1",
                        "tools": ["clock", "events", "mail", "calendar", "pipeline", "approvals", "stakeholders", "delivery"],
                    },
                )
                return
            if path == "/v1/events" and method == "GET":
                self._send(200, {"events": state.events})
                return
            if path.startswith("/v1/events/") and path.endswith("/ack") and method == "POST":
                event_id = path.split("/")[3]
                with state.lock:
                    state.acked_events.append(event_id)
                self._send(200, {"acknowledged": True, "event_id": event_id})
                return
            if path == "/v1/chat/completions" and method == "POST":
                with state.lock:
                    output = dict(state.chat_output)
                self._send(
                    200,
                    {
                        "model": body.get("model", "fixture-model"),
                        "choices": [
                            {
                                "message": {"content": json.dumps(output, sort_keys=True)},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 123, "completion_tokens": 45},
                    },
                )
                return
            if path == "/v1/mail/messages" and method == "POST":
                key = body.get("idempotency_key") or self.headers.get("Idempotency-Key")
                with state.lock:
                    existing = state.mail.get(str(key))
                    if existing is not None:
                        self._send(200, {**existing, "duplicate": True})
                        return
                    record = {
                        "provider_ref": state.ref("mail"),
                        "idempotency_key": key,
                        "accepted_at": state.clock.now().isoformat(),
                        "duplicate": False,
                    }
                    state.mail[str(key)] = record
                self._send(200, record)
                return
            if path.startswith("/v1/mail/messages/") and method == "GET":
                key = path.rsplit("/", 1)[1]
                with state.lock:
                    record = state.mail.get(key)
                self._send(200, record) if record else self._send(404, {"error": "not_found"})
                return
            if path == "/v1/calendar/bookings" and method == "POST":
                key = body.get("idempotency_key") or self.headers.get("Idempotency-Key")
                with state.lock:
                    existing = state.calendar.get(str(key))
                    if existing is not None:
                        self._send(200, existing)
                        return
                    record = {
                        "provider_ref": state.ref("cal"),
                        "idempotency_key": key,
                        "slot": body.get("slot"),
                        "status": "confirmed",
                        "confirmed_at": state.clock.now().isoformat(),
                    }
                    state.calendar[str(key)] = record
                self._send(200, record)
                return
            if path.startswith("/v1/calendar/bookings/") and method == "GET":
                key = path.rsplit("/", 1)[1]
                with state.lock:
                    record = state.calendar.get(key)
                self._send(200, record) if record else self._send(404, {"error": "not_found"})
                return
            if path == "/v1/pipeline/updates" and method == "POST":
                key = body.get("idempotency_key") or self.headers.get("Idempotency-Key")
                with state.lock:
                    existing = state.pipeline.get(str(key))
                    if existing is not None:
                        self._send(200, {**existing, "duplicate": True})
                        return
                    record = {
                        "provider_ref": state.ref("pipe"),
                        "idempotency_key": key,
                        "opportunity_id": body.get("opportunity_id"),
                        "stage": body.get("stage"),
                        "outcome": body.get("outcome"),
                        "reason": body.get("reason"),
                        "metadata": body.get("metadata") or {},
                        "projected_at": state.clock.now().isoformat(),
                        "duplicate": False,
                    }
                    state.pipeline[str(key)] = record
                self._send(200, record)
                return
            if path.startswith("/v1/pipeline/updates/") and method == "GET":
                key = path.rsplit("/", 1)[1]
                with state.lock:
                    record = state.pipeline.get(key)
                self._send(200, record) if record else self._send(404, {"error": "not_found"})
                return
            if path == "/v1/approvals/notifications" and method == "POST":
                key = body.get("idempotency_key") or self.headers.get("Idempotency-Key")
                with state.lock:
                    existing = state.approvals.get(str(key))
                    if existing is not None:
                        self._send(200, {**existing, "duplicate": True})
                        return
                    record = {
                        "provider_ref": state.ref("notice"),
                        "idempotency_key": key,
                        "kind": body.get("kind"),
                        "title": body.get("title"),
                        "body": body.get("body"),
                        "action_id": body.get("action_id"),
                        "notified_at": state.clock.now().isoformat(),
                        "duplicate": False,
                    }
                    state.approvals[str(key)] = record
                self._send(200, record)
                return
            if path.startswith("/v1/approvals/notifications/") and method == "GET":
                key = path.rsplit("/", 1)[1]
                with state.lock:
                    record = state.approvals.get(key)
                self._send(200, record) if record else self._send(404, {"error": "not_found"})
                return
            if path == "/v1/stakeholders/questions" and method == "POST":
                key = body.get("idempotency_key") or self.headers.get("Idempotency-Key")
                with state.lock:
                    existing = state.stakeholders.get(str(key))
                    if existing is not None:
                        self._send(200, {**existing, "duplicate": True})
                        return
                    record = {
                        "provider_ref": state.ref("question"),
                        "idempotency_key": key,
                        "stakeholder_id": body.get("stakeholder_id"),
                        "topic": body.get("topic"),
                        "question": body.get("question"),
                        "work_item_id": body.get("work_item_id"),
                        "asked_at": state.clock.now().isoformat(),
                        "duplicate": False,
                    }
                    state.stakeholders[str(key)] = record
                self._send(200, record)
                return
            if path.startswith("/v1/stakeholders/questions/") and method == "GET":
                key = path.rsplit("/", 1)[1]
                with state.lock:
                    record = state.stakeholders.get(key)
                self._send(200, record) if record else self._send(404, {"error": "not_found"})
                return
            if path in {"/v1/market/orders", "/v1/factory/orders"} and method == "POST":
                store = state.market_orders if path.startswith("/v1/market") else state.forge_orders
                order_id = str(body.get("order_id"))
                with state.lock:
                    existing = store.get(order_id)
                    if existing is not None:
                        payload = {
                            "order_id": existing["order_id"],
                            "status": existing["status"],
                            "accepted_at": existing["accepted_at"],
                            "reviewer": existing.get("reviewer"),
                            "detail": existing.get("detail"),
                            "duplicate": True,
                        }
                        self._send(200, payload)
                        return
                    now_iso = state.clock.now().isoformat()
                    record = {
                        "order_id": order_id,
                        "status": "accepted",
                        "accepted_at": now_iso,
                        "updated_at": now_iso,
                        "reviewer": body.get("acceptance_reviewer"),
                        "detail": "accepted by local contract fixture",
                        "request": body,
                    }
                    store[order_id] = record
                    payload = {
                        "order_id": record["order_id"],
                        "status": record["status"],
                        "accepted_at": record["accepted_at"],
                        "reviewer": record["reviewer"],
                        "detail": record["detail"],
                        "duplicate": False,
                    }
                    fail_after_accept = path in state.fail_after_accept_once
                    if fail_after_accept:
                        state.fail_after_accept_once.discard(path)
                if fail_after_accept:
                    self._send(500, {"error": "accepted_but_response_lost"})
                    return
                self._send(200, payload)
                return
            if (
                path.startswith("/v1/market/orders/")
                or path.startswith("/v1/factory/orders/")
            ) and method == "GET":
                store = state.market_orders if path.startswith("/v1/market") else state.forge_orders
                order_id = path.rsplit("/", 1)[1]
                with state.lock:
                    record = store.get(order_id)
                if record is None:
                    self._send(404, {"error": "not_found"})
                    return
                self._send(
                    200,
                    {
                        "order_id": record["order_id"],
                        "status": record["status"],
                        "updated_at": record["updated_at"],
                        "detail": record["detail"],
                        "reviewer": record["reviewer"],
                        "metadata": {},
                    },
                )
                return
            self._send(404, {"error": "not_found", "path": path})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

    return Handler


class FixtureHttpServer:
    def __init__(self, clock: DeterministicClock) -> None:
        self.state = ContractFixtureState(clock)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self.state))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "FixtureHttpServer":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def calls(self, method: str | None = None, prefix: str | None = None) -> list[dict[str, Any]]:
        with self.state.lock:
            rows = list(self.state.calls)
        if method:
            rows = [row for row in rows if row["method"] == method]
        if prefix:
            rows = [row for row in rows if row["path"].startswith(prefix)]
        return rows


@pytest.fixture
def contract_server():
    clock = DeterministicClock("2026-01-05T08:00:00+00:00")
    with FixtureHttpServer(clock) as server:
        server.clock = clock
        yield server
