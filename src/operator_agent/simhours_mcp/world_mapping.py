"""ALL WORLD TOOL NAMES AND ARGUMENT SHAPES BELOW ARE UNVERIFIED.

Sim Hours has not published the names or input schemas of the tools exposed at
``world.mcp_url``.  This module is the single place to correct them after a
practice run: the real names and schemas are saved to
``<artifact_dir>/simhours/world-tools-<run_id>.json`` by ``start_session``.

Defaults are guesses only.  ``SIMHOURS_WORLD_TOOLS_JSON`` overrides any entry
by logical key, e.g. ``{"mail_send": "real_tool_name"}``.  A tool missing from
the world's ``tools/list`` is treated as unavailable rather than silently
succeeding.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping

# UNVERIFIED defaults: replace via SIMHOURS_WORLD_TOOLS_JSON once real schemas
# are observed from a practice run.
WORLD_TOOL_DEFAULTS: dict[str, str] = {
    "mail_send": "send_mail",
    "mail_lookup": "get_sent_mail",
    "calendar_book": "book_call",
    "calendar_lookup": "get_booking",
    "calendar_slots": "list_available_slots",
    "pipeline_project": "update_pipeline",
    "pipeline_lookup": "get_pipeline_update",
    "approvals_notify": "notify_owner",
    "approvals_lookup": "get_owner_notification",
    "stakeholders_ask": "ask_stakeholder",
    "stakeholders_lookup": "get_stakeholder_question",
    "delivery_submit": "submit_order",
    "delivery_status": "get_order",
    "prospects_list": "list_prospects",
}

# Logical keys that mutate the world.  Every one is blocked at the WorldClient
# boundary after a stop (and checked again by the service control fence).
MUTATING_TOOL_KEYS: frozenset[str] = frozenset(
    {
        "mail_send",
        "calendar_book",
        "pipeline_project",
        "approvals_notify",
        "stakeholders_ask",
        "delivery_submit",
    }
)


def resolve_tool_map(overrides: Mapping[str, str] | None) -> dict[str, str]:
    merged = dict(WORLD_TOOL_DEFAULTS)
    if overrides:
        for key, value in overrides.items():
            if str(key) in merged:
                merged[str(key)] = str(value)
    return merged


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any, fallback: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return fallback or datetime.now(timezone.utc)


def _pick(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


# ---------------------------------------------------------------------------
# Argument builders (logical port -> tool arguments). UNVERIFIED payload shapes.
# ---------------------------------------------------------------------------


def build_mail_send_args(message: Any) -> dict[str, Any]:
    return {
        "idempotency_key": message.idempotency_key,
        "to": message.to_address,
        "contact_id": message.contact_id,
        "subject": message.subject,
        "body": message.body,
        "action_type": message.action_type,
        "operation_id": message.operation_id,
        "prospect_id": message.prospect_id,
        "action_id": message.action_id,
        "metadata": message.metadata,
    }


def build_lookup_args(idempotency_key: str) -> dict[str, Any]:
    return {"idempotency_key": idempotency_key}


def build_calendar_book_args(request: Any) -> dict[str, Any]:
    return {
        "idempotency_key": request.idempotency_key,
        "contact_id": request.contact_id,
        "prospect_id": request.prospect_id,
        "slot": _iso(request.slot),
        "duration_minutes": request.duration_minutes,
        "purpose": request.purpose,
        "metadata": request.metadata,
    }


def build_calendar_slots_args(after: datetime | None, count: int) -> dict[str, Any]:
    return {
        "after": _iso(after) if after is not None else None,
        "count": int(count),
    }


def build_pipeline_project_args(update: Any) -> dict[str, Any]:
    return {
        "idempotency_key": update.idempotency_key,
        "opportunity_id": update.opportunity_id,
        "stage": update.stage,
        "outcome": update.outcome,
        "reason": update.reason,
        "metadata": update.metadata,
    }


def build_owner_notify_args(notification: Any) -> dict[str, Any]:
    return {
        "idempotency_key": notification.idempotency_key,
        "kind": notification.kind,
        "title": notification.title,
        "body": notification.body,
        "action_id": notification.action_id,
        "metadata": notification.metadata,
    }


def build_stakeholder_ask_args(question: Any) -> dict[str, Any]:
    return {
        "idempotency_key": question.idempotency_key,
        "stakeholder_id": question.stakeholder_id,
        "topic": question.topic,
        "question": question.question,
        "work_item_id": question.work_item_id,
        "metadata": question.metadata,
    }


def build_delivery_submit_args(request: Any) -> dict[str, Any]:
    return request.model_dump(mode="json")


def build_delivery_status_args(order_id: str) -> dict[str, Any]:
    return {"order_id": order_id}


def build_prospects_list_args() -> dict[str, Any]:
    return {}


# ---------------------------------------------------------------------------
# Response parsers. UNVERIFIED: accept several common aliases and never crash.
# ---------------------------------------------------------------------------


def extract_result_payload(raw: Any) -> dict[str, Any]:
    """Normalize an MCP tools/call result into a plain dict."""
    if not isinstance(raw, dict):
        return {"value": raw}
    if raw.get("isError"):
        message = ""
        content = raw.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict):
                message = str(first.get("text") or first.get("value") or "")
        raise_world_tool_error = message or "world_tool_returned_error"
        raise LookupError(raise_world_tool_error)
    structured = raw.get("structuredContent") or raw.get("structured_content")
    if isinstance(structured, dict):
        # Some servers wrap the tool output under "result".
        nested = structured.get("result")
        if len(structured) == 1 and isinstance(nested, dict):
            return nested
        return structured
    content = raw.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
    for text in texts:
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            nested = parsed.get("result")
            if len(parsed) == 1 and isinstance(nested, dict):
                return nested
            return parsed
    if len(texts) == 1:
        return {"text": texts[0]}
    if texts:
        return {"text": "\n".join(texts)}
    return {}


def parse_mail_send(raw: Any, message: Any, clock_now: datetime) -> dict[str, Any]:
    data = extract_result_payload(raw)
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "message_id", "messageId")
    if provider_ref is None:
        raise ValueError("mail_send_response_missing_provider_ref")
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or message.idempotency_key),
        "accepted_at": _parse_dt(_pick(data, "accepted_at", "acceptedAt", "created_at", "at"), clock_now),
        "duplicate": bool(_pick(data, "duplicate", "deduplicated") or False),
    }


def parse_mail_lookup(raw: Any, idempotency_key: str) -> dict[str, Any] | None:
    data = extract_result_payload(raw)
    if not data:
        return None
    if data.get("found") is False or data.get("exists") is False:
        return None
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "message_id", "messageId")
    if provider_ref is None:
        # A lookup result without an identity means "not found" only when the
        # payload explicitly says so; otherwise treat as indeterminate.
        if data.get("not_found") or data.get("status") in {"not_found", "missing"}:
            return None
        raise ValueError("mail_lookup_response_missing_provider_ref")
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or idempotency_key),
        "accepted_at": _parse_dt(_pick(data, "accepted_at", "acceptedAt", "created_at", "at")),
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_calendar_book(raw: Any, request: Any, clock_now: datetime) -> dict[str, Any]:
    data = extract_result_payload(raw)
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "booking_id", "bookingId")
    if provider_ref is None:
        raise ValueError("calendar_book_response_missing_provider_ref")
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or request.idempotency_key),
        "slot": _parse_dt(_pick(data, "slot", "start", "start_time", "startTime"), request.slot),
        "status": str(_pick(data, "status") or "confirmed"),
        "confirmed_at": _parse_dt(_pick(data, "confirmed_at", "confirmedAt", "at"), clock_now),
    }


def parse_calendar_lookup(raw: Any, idempotency_key: str) -> dict[str, Any] | None:
    data = extract_result_payload(raw)
    if not data:
        return None
    if data.get("found") is False or data.get("exists") is False:
        return None
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "booking_id", "bookingId")
    if provider_ref is None:
        if data.get("not_found") or data.get("status") in {"not_found", "missing", "cancelled", "canceled"}:
            return None
        raise ValueError("calendar_lookup_response_missing_provider_ref")
    if str(_pick(data, "status") or "").lower() in {"cancelled", "canceled"}:
        return None
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or idempotency_key),
        "slot": _parse_dt(_pick(data, "slot", "start", "start_time", "startTime")),
        "status": str(_pick(data, "status") or "confirmed"),
        "confirmed_at": _parse_dt(_pick(data, "confirmed_at", "confirmedAt", "at")),
    }


def parse_calendar_slots(raw: Any) -> list[datetime]:
    data = extract_result_payload(raw)
    items = None
    for key in ("slots", "available_slots", "availableSlots", "times", "items"):
        if isinstance(data.get(key), list):
            items = data[key]
            break
    if items is None and isinstance(data.get("value"), list):
        items = data["value"]
    result: list[datetime] = []
    for item in items or []:
        if isinstance(item, dict):
            raw_slot = _pick(item, "slot", "start", "start_time", "startTime", "at", "time")
        else:
            raw_slot = item
        if isinstance(raw_slot, str) and raw_slot.strip():
            try:
                parsed = datetime.fromisoformat(raw_slot.replace("Z", "+00:00"))
            except ValueError:
                continue
            result.append(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))
    return result


def parse_pipeline_project(raw: Any, update: Any, clock_now: datetime) -> dict[str, Any]:
    data = extract_result_payload(raw)
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "update_id", "updateId")
    if provider_ref is None:
        raise ValueError("pipeline_project_response_missing_provider_ref")
    projected_at = _parse_dt(_pick(data, "projected_at", "projectedAt", "at"), clock_now)
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or update.idempotency_key),
        "opportunity_id": str(_pick(data, "opportunity_id", "opportunityId") or update.opportunity_id),
        "stage": str(_pick(data, "stage") or update.stage),
        "outcome": _pick(data, "outcome") if _pick(data, "outcome") is not None else update.outcome,
        "reason": _pick(data, "reason") if _pick(data, "reason") is not None else update.reason,
        "metadata": _pick(data, "metadata") or update.metadata,
        "projected_at": projected_at,
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_pipeline_lookup(raw: Any, idempotency_key: str) -> dict[str, Any] | None:
    data = extract_result_payload(raw)
    if not data:
        return None
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "update_id", "updateId")
    if provider_ref is None:
        if data.get("not_found") or data.get("found") is False:
            return None
        raise ValueError("pipeline_lookup_response_missing_provider_ref")
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or idempotency_key),
        "opportunity_id": _pick(data, "opportunity_id", "opportunityId"),
        "stage": _pick(data, "stage"),
        "outcome": _pick(data, "outcome"),
        "reason": _pick(data, "reason"),
        "metadata": _pick(data, "metadata") or {},
        "projected_at": _parse_dt(_pick(data, "projected_at", "projectedAt", "at")),
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_owner_notify(raw: Any, notification: Any, clock_now: datetime) -> dict[str, Any]:
    data = extract_result_payload(raw)
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "notification_id", "notificationId")
    if provider_ref is None:
        raise ValueError("owner_notify_response_missing_provider_ref")
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or notification.idempotency_key),
        "kind": str(_pick(data, "kind") or notification.kind),
        "title": str(_pick(data, "title") or notification.title),
        "body": str(_pick(data, "body") or notification.body),
        "action_id": _pick(data, "action_id", "actionId") or notification.action_id,
        "notified_at": _parse_dt(_pick(data, "notified_at", "notifiedAt", "at"), clock_now),
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_notification_lookup(raw: Any, idempotency_key: str, kind: str) -> dict[str, Any] | None:
    data = extract_result_payload(raw)
    if not data:
        return None
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "notification_id", "question_id")
    if provider_ref is None:
        if data.get("not_found") or data.get("found") is False:
            return None
        raise ValueError(f"{kind}_lookup_response_missing_provider_ref")
    at_key = "notified_at" if kind == "approvals" else "asked_at"
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or idempotency_key),
        "kind": _pick(data, "kind"),
        "title": _pick(data, "title"),
        "body": _pick(data, "body"),
        "stakeholder_id": _pick(data, "stakeholder_id", "stakeholderId"),
        "topic": _pick(data, "topic"),
        "question": _pick(data, "question"),
        "work_item_id": _pick(data, "work_item_id", "workItemId"),
        "action_id": _pick(data, "action_id", "actionId"),
        at_key: _parse_dt(_pick(data, at_key, at_key.replace("_at", "At"), "at")),
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_stakeholder_ask(raw: Any, question: Any, clock_now: datetime) -> dict[str, Any]:
    data = extract_result_payload(raw)
    provider_ref = _pick(data, "provider_ref", "providerRef", "id", "ref", "question_id", "questionId")
    if provider_ref is None:
        raise ValueError("stakeholder_ask_response_missing_provider_ref")
    return {
        "provider_ref": str(provider_ref),
        "idempotency_key": str(_pick(data, "idempotency_key", "idempotencyKey") or question.idempotency_key),
        "stakeholder_id": str(_pick(data, "stakeholder_id", "stakeholderId") or question.stakeholder_id),
        "topic": str(_pick(data, "topic") or question.topic),
        "question": str(_pick(data, "question") or question.question),
        "work_item_id": _pick(data, "work_item_id", "workItemId") or question.work_item_id,
        "asked_at": _parse_dt(_pick(data, "asked_at", "askedAt", "at"), clock_now),
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_delivery_submit(raw: Any, request: Any, clock_now: datetime) -> dict[str, Any]:
    data = extract_result_payload(raw)
    order_id = _pick(data, "order_id", "orderId", "id") or request.order_id
    status = _pick(data, "status") or "accepted"
    return {
        "order_id": str(order_id),
        "status": str(status),
        "accepted_at": _parse_dt(_pick(data, "accepted_at", "acceptedAt", "created_at", "at"), clock_now),
        "reviewer": _pick(data, "reviewer"),
        "detail": _pick(data, "detail"),
        "duplicate": bool(_pick(data, "duplicate") or False),
    }


def parse_delivery_status(raw: Any, order_id: str) -> dict[str, Any] | None:
    data = extract_result_payload(raw)
    if not data:
        return None
    if data.get("not_found") or data.get("found") is False:
        return None
    status = _pick(data, "status")
    if status is None:
        raise ValueError("delivery_status_response_missing_status")
    resolved_id = _pick(data, "order_id", "orderId", "id") or order_id
    return {
        "order_id": str(resolved_id),
        "status": str(status),
        "updated_at": _parse_dt(_pick(data, "updated_at", "updatedAt", "at", "accepted_at")),
        "detail": _pick(data, "detail"),
        "reviewer": _pick(data, "reviewer"),
        "metadata": _pick(data, "metadata") or {},
    }


def parse_prospects(raw: Any) -> list[dict[str, Any]]:
    """Parse a tolerant list of prospects from an UNVERIFIED read-tool result."""
    data = extract_result_payload(raw)
    items: Any = None
    for key in ("prospects", "items", "results", "teams", "leads", "data"):
        if isinstance(data.get(key), list):
            items = data[key]
            break
    if items is None and isinstance(data.get("value"), list):
        items = data["value"]
    if items is None:
        return []
    return [item for item in items if isinstance(item, dict)]
