"""Sanitized contract and capability inventory for Operator services.

Local fixtures are verified locally. The external Sim Hours Operator contract has
not been exercised without sandbox credentials, so those entries are explicitly
marked unverified/blocked rather than claimed as integrated.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

INVENTORY: list[dict[str, Any]] = [
    {
        "service": "events/auth",
        "endpoint": "POST /v1/events",
        "direction": "inbound",
        "auth": "source token / adapter-verified identity",
        "idempotency": "dedupe on verified (source, external_event_id)",
        "lookup": "n/a",
        "ordering": "at-least-once delivery; out-of-order tolerated by event identity",
        "notes": "Inbound event is persisted with fact and work in one transaction before ack.",
    },
    {
        "service": "clock",
        "endpoint": "clock.now",
        "direction": "inbound",
        "auth": "internal deterministic clock (fake) / market clock mapping",
        "idempotency": "n/a",
        "lookup": "n/a",
        "ordering": "monotonic simulated time; kill switch uses wall clock",
        "notes": "Local deterministic clock; Sim Hours market-clock mapping unverified externally.",
    },
    {
        "service": "mail",
        "endpoint": "mail.send",
        "direction": "outbound",
        "auth": "adapter sandbox identity",
        "idempotency": "idempotency key = stable operation_id",
        "lookup": "lookup(idempotency_key) returns provider reference or confirmed absence",
        "ordering": "per-operation sequence; duplicate key returns same provider reference",
        "notes": "Local fake verified; external Sim Hours mail endpoint unverified.",
    },
    {
        "service": "calendar",
        "endpoint": "calendar.book",
        "direction": "outbound",
        "auth": "adapter sandbox identity",
        "idempotency": "idempotency key = stable operation_id",
        "lookup": "lookup(idempotency_key) returns booking or confirmed absence",
        "ordering": "slot confirmed on response",
        "notes": "Local fake verified; external calendar endpoint unverified.",
    },
    {
        "service": "pipeline",
        "endpoint": "pipeline.project",
        "direction": "outbound",
        "auth": "adapter sandbox identity",
        "idempotency": "idempotency key = operation_id",
        "lookup": "last projected record by opportunity",
        "ordering": "latest committed state projected; duplicates deduplicated",
        "notes": "Local fake verified; external pipeline endpoint unverified.",
    },
    {
        "service": "approvals",
        "endpoint": "approvals.notify",
        "direction": "outbound (owner channel) / inbound authenticated commands",
        "auth": "owner channel token; scoped stakeholder token",
        "idempotency": "idempotency key = notification key",
        "lookup": "lookup(idempotency_key)",
        "ordering": "owner decision applied to exact payload hash/version revision",
        "notes": "Local fake verified; external approvals queue unverified.",
    },
    {
        "service": "stakeholder discovery",
        "endpoint": "stakeholders.ask",
        "direction": "outbound question / inbound scoped answer",
        "auth": "registered stakeholder channel scope per topic",
        "idempotency": "idempotency key = question key",
        "lookup": "lookup(idempotency_key)",
        "ordering": "answer applied only through owner command path with authority",
        "notes": "Local fake verified; external endpoint unverified.",
    },
    {
        "service": "delivery",
        "endpoint": "delivery.submit_order",
        "direction": "outbound",
        "auth": "Factory contract v1 service identity",
        "idempotency": "stable order_id (re-submit returns same order, no second effect)",
        "lookup": "order_status(order_id) returns accepted/status or confirmed absence",
        "ordering": "status read after commit; lost response reconciled by order_id",
        "notes": "Local Forge Factory v1 fake verified; external Factory sandbox unverified.",
    },
    {
        "service": "delivery-status",
        "endpoint": "delivery.order_status",
        "direction": "outbound lookup",
        "auth": "Factory contract v1 service identity",
        "idempotency": "read-only",
        "lookup": "returns OrderStatus or None (confirmed absence); errors are indeterminate",
        "ordering": "monotonic order history in local fake",
        "notes": "Local fake verified; external lookup semantics unverified.",
    },
    {
        "service": "model",
        "endpoint": "model.invoke",
        "direction": "outbound",
        "auth": "approved model provider credentials when enabled",
        "idempotency": "single structured call per step",
        "lookup": "n/a",
        "ordering": "synchronous; spend reserved before call and settled from usage",
        "notes": "Scripted deterministic model verified offline; approved provider smoke opt-in.",
    },
]


def contract_inventory(profile: str = "local") -> dict[str, Any]:
    external_profile = profile != "local"
    entries: list[dict[str, Any]] = []
    for item in INVENTORY:
        entry = dict(item)
        if external_profile and item["service"] not in {"clock"}:
            entry["contract_status"] = "unverified_external"
            entry["blocked_dependency"] = (
                "Sim Hours Operator contract credentials and verified mapping; "
                "exercised only through local typed fakes until verified"
            )
        else:
            entry["contract_status"] = "verified_local_fixture"
            entry["blocked_dependency"] = None
        entries.append(entry)
    unresolved = [e["endpoint"] for e in entries if e["contract_status"] != "verified_local_fixture"]
    return {
        "profile": profile,
        "sanitized": True,
        "sources": "Local typed fakes and interim packet; no credentials or secret values included.",
        "entries": entries,
        "unresolved": unresolved,
    }


def record_inventory(path: Path, profile: str = "local") -> dict[str, Any]:
    inventory = contract_inventory(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    return inventory
