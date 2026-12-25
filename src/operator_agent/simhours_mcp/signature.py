"""Standard Webhooks signature verification and replay protection for /mcp."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any, Iterable

from standardwebhooks import Webhook, WebhookVerificationError

from ..persistence.db import Database

WEBHOOK_CLAIM_STALE_SECONDS = 300.0


class WebhookReplayStore:
    """Durable webhook-id claim table so replays never act twice across restarts."""

    def __init__(self, db: Database, *, stale_after_seconds: float = WEBHOOK_CLAIM_STALE_SECONDS) -> None:
        self.db = db
        self.stale_after_seconds = float(stale_after_seconds)
        self._active: set[str] = set()
        self._active_lock = threading.RLock()

    @staticmethod
    def _claim_age_seconds(created_at: Any, now: datetime) -> float | None:
        if not isinstance(created_at, str) or not created_at.strip():
            return None
        try:
            parsed = datetime.fromisoformat(created_at.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (now - parsed.astimezone(timezone.utc)).total_seconds()

    def claim(self, webhook_id: str) -> tuple[str, dict[str, Any] | None]:
        """Atomically claim ``webhook_id``.

        Returns ``("new", None)`` for the first caller, ``("cached", answer)``
        when a completed response exists, or ``("in_progress", None)`` when
        another request with the same id is still being processed. A pending
        claim left behind by a crashed worker becomes reclaimable after the
        stale timeout so a retry can finish instead of getting 409 forever.
        """
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        with self._active_lock:
            locally_active = webhook_id in self._active
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM simhours_webhooks WHERE webhook_id=?", (webhook_id,)
            ).fetchone()
            if existing is not None:
                if existing["status"] == "done" and existing["response_status"] is not None:
                    headers = json.loads(existing["response_headers"] or "[]")
                    body = bytes(existing["response_body"] or b"")
                    with self._active_lock:
                        self._active.discard(webhook_id)
                    return (
                        "cached",
                        {
                            "status": int(existing["response_status"]),
                            "headers": [(str(k), str(v)) for k, v in headers],
                            "body": body,
                        },
                    )
                age = self._claim_age_seconds(existing["created_at"], now_dt)
                if not locally_active or age is None or age >= self.stale_after_seconds:
                    conn.execute(
                        "UPDATE simhours_webhooks SET created_at=? "
                        "WHERE webhook_id=? AND status='pending'",
                        (now, webhook_id),
                    )
                else:
                    return "in_progress", None
            else:
                conn.execute(
                    "INSERT INTO simhours_webhooks(webhook_id, status, created_at) "
                    "VALUES(?, 'pending', ?)",
                    (webhook_id, now),
                )
        with self._active_lock:
            self._active.add(webhook_id)
        return "new", None

    def complete(
        self,
        webhook_id: str,
        status: int,
        headers: Iterable[tuple[bytes, bytes]],
        body: bytes,
    ) -> None:
        stored_headers = []
        for key, value in headers:
            name = key.decode("latin-1").lower()
            if name in {"content-length", "transfer-encoding", "connection"}:
                continue
            stored_headers.append([name, value.decode("latin-1")])
        now = datetime.now(timezone.utc).isoformat()
        self.db.execute(
            "UPDATE simhours_webhooks SET status='done', response_status=?, "
            "response_headers=?, response_body=?, completed_at=? WHERE webhook_id=?",
            (status, json.dumps(stored_headers), body, now, webhook_id),
        )
        with self._active_lock:
            self._active.discard(webhook_id)

    def release(self, webhook_id: str) -> None:
        self.db.execute(
            "DELETE FROM simhours_webhooks WHERE webhook_id=? AND status='pending'",
            (webhook_id,),
        )
        with self._active_lock:
            self._active.discard(webhook_id)


class WebhookSignatureMiddleware:
    """ASGI middleware enforcing Standard Webhooks headers on the MCP endpoint.

    Disabled when no secret is configured (the app refuses to start unsigned on
    non-local profiles unless ``OPERATOR_ALLOW_UNSIGNED=1``).
    """

    def __init__(
        self,
        app: Any,
        *,
        secret: str | None,
        store: WebhookReplayStore | None,
    ) -> None:
        self.app = app
        self.enabled = bool(secret)
        self._webhook = Webhook(secret) if secret else None
        self._store = store

    async def _send_json(self, send: Any, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return

        body = b""
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers") or []
        }
        try:
            assert self._webhook is not None
            self._webhook.verify(body, headers, json_parse=False)
        except WebhookVerificationError:
            await self._send_json(send, 401, {"error": "invalid_signature"})
            return
        except Exception:  # noqa: BLE001 - malformed headers fail closed
            await self._send_json(send, 401, {"error": "invalid_signature"})
            return

        webhook_id = headers.get("webhook-id") or ""
        if not webhook_id:
            await self._send_json(send, 401, {"error": "missing_webhook_id"})
            return

        if self._store is not None:
            status, cached = self._store.claim(webhook_id)
            if status == "cached" and cached is not None:
                cached_headers = list(cached["headers"])
                cached_headers = [
                    (k.encode("latin-1"), v.encode("latin-1"))
                    for k, v in cached_headers
                    if k.lower() != "content-length"
                ]
                cached_headers.append(
                    (b"content-length", str(len(cached["body"])).encode())
                )
                await send(
                    {
                        "type": "http.response.start",
                        "status": cached["status"],
                        "headers": cached_headers,
                    }
                )
                await send({"type": "http.response.body", "body": cached["body"]})
                return
            if status == "in_progress":
                await self._send_json(
                    send, 409, {"error": "duplicate_webhook_in_progress"}
                )
                return

        replay_done = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal replay_done
            if not replay_done:
                replay_done = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        response_status = 500
        response_headers: list[tuple[bytes, bytes]] = []
        response_body = bytearray()

        async def capture_send(message: dict[str, Any]) -> None:
            nonlocal response_status, response_headers
            if message["type"] == "http.response.start":
                response_status = int(message["status"])
                response_headers = list(message.get("headers") or [])
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, replay_receive, capture_send)
        except BaseException:
            if self._store is not None:
                try:
                    self._store.release(webhook_id)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if self._store is not None:
            try:
                self._store.complete(
                    webhook_id,
                    response_status,
                    response_headers,
                    bytes(response_body),
                )
            except Exception:  # noqa: BLE001 - response already delivered
                pass
