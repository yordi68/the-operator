#!/usr/bin/env python3
"""Opt-in HTTP contract smoke for the packaged Operator Agent service.

Uses only the Python standard library so it works both from the host and from
the runtime container. By default it verifies:
  * GET /health and GET /ready (including schema migration readiness)
  * invalid event payload (forged source field) is rejected with 422
  * a synthetic new_prospect event is accepted and produces one sent action
  * replaying the same event with the same event id does not create a second
    effect

Pass --verify-only to verify readiness and an existing persisted effect after
a container restart without submitting another event.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

MIN_SCHEMA_VERSION = 2
RECEIVED_AT = "2026-01-05T08:00:00Z"
DEFAULT_SOURCE_TOKEN = "local-market-token"
DEFAULT_OWNER_TOKEN = "owner-token-ada"


def _request(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    data = None
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = raw.decode("utf-8", errors="replace")
    return status, body


def _require_object(body: Any, label: str) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise RuntimeError(f"{label}: expected JSON object, got {type(body).__name__}")
    return body


def _get_json(base_url: str, path: str, *, timeout: float) -> dict[str, Any]:
    status, body = _request("GET", f"{base_url}{path}", timeout=timeout)
    if status != 200:
        raise RuntimeError(f"GET {path} failed: HTTP {status}: {body!r}")
    return _require_object(body, f"GET {path}")


def _sent_actions(
    base_url: str,
    prospect_id: str,
    *,
    owner_token: str,
    timeout: float,
) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"status": "sent", "prospect_id": prospect_id})
    status, body = _request(
        "GET",
        f"{base_url}/local/actions?{query}",
        headers={"Authorization": f"Bearer {owner_token}"},
        timeout=timeout,
    )
    if status != 200:
        raise RuntimeError(f"GET /local/actions failed: HTTP {status}: {body!r}")
    if not isinstance(body, list):
        raise RuntimeError(f"GET /local/actions: expected JSON list, got {type(body).__name__}")
    return body


def _wait_for_sent_actions(
    base_url: str,
    prospect_id: str,
    *,
    owner_token: str,
    timeout: float,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while True:
        actions = _sent_actions(
            base_url,
            prospect_id,
            owner_token=owner_token,
            timeout=min(timeout, 10.0),
        )
        if actions:
            return actions
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"no sent action appeared for prospect {prospect_id!r} within {timeout:.1f}s"
            )
        time.sleep(0.5)


def _event_payload(prospect_id: str, external_event_id: str) -> dict[str, Any]:
    contact_id = f"{prospect_id}-contact"
    return {
        "event_id": external_event_id,
        "external_event_id": external_event_id,
        "type": "new_prospect",
        "received_at": RECEIVED_AT,
        "prospect_id": prospect_id,
        "contact_id": contact_id,
        "text": "We have one backlog item with clear acceptance criteria.",
        "metadata": {
            "company": "Container Smoke Team",
            "contact_name": "Sam Rivera",
            "contact_email": f"sam.{prospect_id}@smoke.example",
        },
        "schema_version": "1",
    }


def run(
    base_url: str,
    *,
    prospect_id: str,
    event_id: str,
    timeout: float,
    verify_only: bool,
    source_token: str = DEFAULT_SOURCE_TOKEN,
    owner_token: str = DEFAULT_OWNER_TOKEN,
) -> int:
    base_url = base_url.rstrip("/")
    source_headers = {"Authorization": f"Bearer {source_token}"}
    owner_headers = {"Authorization": f"Bearer {owner_token}"}

    health = _get_json(base_url, "/health", timeout=timeout)
    if health.get("status") != "ok":
        raise RuntimeError(f"/health not ok: {health!r}")
    profile = health.get("profile")
    print(f"health: ok (profile={profile})")

    ready = _get_json(base_url, "/ready", timeout=timeout)
    schema_version = ready.get("schema_version")
    if ready.get("status") != "ready" or not isinstance(schema_version, int):
        raise RuntimeError(f"/ready is not ready: {ready!r}")
    if schema_version < MIN_SCHEMA_VERSION:
        raise RuntimeError(
            f"/ready schema_version {schema_version} < required {MIN_SCHEMA_VERSION}"
        )
    print(f"ready: ready (schema_version={schema_version})")

    if verify_only:
        actions = _sent_actions(
            base_url, prospect_id, owner_token=owner_token, timeout=timeout
        )
        if not actions:
            raise RuntimeError(
                f"expected persisted sent action for prospect {prospect_id!r}, found none"
            )
        print(
            f"persisted effect: {len(actions)} sent action(s) for prospect {prospect_id}"
        )
        return 0

    forged = _event_payload(prospect_id, f"{event_id}-forged")
    forged["source"] = "forged_source"
    status, body = _request(
        "POST",
        f"{base_url}/local/events",
        payload=forged,
        headers=source_headers,
        timeout=timeout,
    )
    if status != 422:
        raise RuntimeError(
            f"forged source event should be rejected with 422, got HTTP {status}: {body!r}"
        )
    print("validation: forged source field rejected (HTTP 422)")

    payload = _event_payload(prospect_id, event_id)
    status, body = _request(
        "POST",
        f"{base_url}/local/events",
        payload=payload,
        timeout=timeout,
    )
    if status != 401:
        raise RuntimeError(
            f"unauthenticated local event should be rejected with 401, got HTTP {status}: {body!r}"
        )
    print("auth: unauthenticated local event rejected (HTTP 401)")

    status, body = _request(
        "POST",
        f"{base_url}/local/events",
        payload=payload,
        headers=source_headers,
        timeout=timeout,
    )
    if status != 202:
        raise RuntimeError(f"synthetic event rejected: HTTP {status}: {body!r}")
    response = _require_object(body, "POST /local/events")
    response_status = response.get("status")
    if response_status in {"rejected", "error"}:
        raise RuntimeError(f"synthetic event not accepted: {response!r}")
    work_item_id = response.get("work_item_id")
    if response_status == "deduplicated":
        print(f"event: deduplicated event_id={response.get('event_id')}")
    else:
        if not work_item_id:
            raise RuntimeError(
                f"synthetic event response missing work_item_id: {response!r}"
            )
        print(
            f"event: accepted work_item_id={work_item_id} "
            f"event_id={response.get('event_id')}"
        )

    actions = _wait_for_sent_actions(
        base_url, prospect_id, owner_token=owner_token, timeout=timeout
    )
    first_count = len(actions)
    print(f"effect: {first_count} sent action(s) for prospect {prospect_id}")

    # Replaying the same event after acceptance must be idempotent: one effect.
    status, body = _request(
        "POST",
        f"{base_url}/local/events",
        payload=payload,
        headers=source_headers,
        timeout=timeout,
    )
    if status != 202:
        raise RuntimeError(f"duplicate event should be accepted idempotently: HTTP {status}: {body!r}")
    replay_actions = _sent_actions(
        base_url, prospect_id, owner_token=owner_token, timeout=timeout
    )
    if len(replay_actions) != first_count:
        raise RuntimeError(
            "duplicate event created an extra sent action: "
            f"before={first_count}, after={len(replay_actions)}"
        )
    print(f"replay: duplicate event kept sent action count at {first_count}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.environ.get("OPERATOR_BASE_URL", "http://127.0.0.1:8000"),
        help="Operator HTTP base URL (default: OPERATOR_BASE_URL or localhost:8000)",
    )
    parser.add_argument(
        "--prospect-id",
        default=f"container-smoke-{uuid.uuid4().hex[:12]}",
        help="Prospect id used for the synthetic event and effect assertions",
    )
    parser.add_argument(
        "--event-id",
        default=None,
        help="Deterministic event id (default: derived from prospect id)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Overall wait timeout in seconds for readiness/effects",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Only verify /health, /ready and an existing persisted sent action",
    )
    parser.add_argument(
        "--source-token",
        default=os.environ.get("OPERATOR_SOURCE_TOKEN", DEFAULT_SOURCE_TOKEN),
        help="Local ingress token for /local/events (default: OPERATOR_SOURCE_TOKEN or the local default)",
    )
    parser.add_argument(
        "--owner-token",
        default=os.environ.get("OPERATOR_OWNER_TOKEN", DEFAULT_OWNER_TOKEN),
        help="Owner token for /local/actions (default: OPERATOR_OWNER_TOKEN or the local default)",
    )
    args = parser.parse_args(argv)
    event_id = args.event_id or f"{args.prospect_id}-evt"
    try:
        return run(
            args.base_url,
            prospect_id=args.prospect_id,
            event_id=event_id,
            timeout=args.timeout,
            verify_only=args.verify_only,
            source_token=args.source_token,
            owner_token=args.owner_token,
        )
    except Exception as exc:  # noqa: BLE001 - CLI reports failure clearly
        print(f"contract smoke failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
