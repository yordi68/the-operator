"""Standard Webhooks signature verification and replay protection for /mcp."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable

from standardwebhooks import Webhook, WebhookVerificationError

from ..persistence.db import Database


class WebhookReplayStore:
    """Durable webhook-id claim table so replays never act twice across restarts."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def claim(self, webhook_id: str) -> tuple[str, dict[str, Any] | None]:
        """Atomically claim ``webhook_id``.

        Returns ``("new", None)`` for the first caller, ``("cached", answer)``
        when a completed response exists, or ``("in_progress", None)`` when
        another request with the same id is still being processed.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM simhours_webhooks WHERE webhook_id=?", (webhook_id,)
            ).fetchone()
            if existing is not None:
                if existing["status"] == "done" and existing["response_status"] is not None:
                    headers = json.loads(existing["response_headers"] or "[]")
                    body = bytes(existing["response_body"] or b"")
                    return (
                        "cached",
                        {
                            "status": int(existing["response_status"]),
                            "headers": [(str(k), str(v)) for k, v in headers],
                            "body": body,
                        },
                    )
                return "in_progress", None
            conn.execute(
                "INSERT INTO simhours_webhooks(webhook_id, status, created_at) "
                "VALUES(?, 'pending', ?)",
                (webhook_id, now),
            )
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

    def release(self, webhook_id: str) -> None:
        self.db.execute(
            "DELETE FROM simhours_webhooks WHERE webhook_id=? AND status='pending'",
            (webhook_id,),
        )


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
