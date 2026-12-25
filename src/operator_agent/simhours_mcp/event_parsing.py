"""Tolerant parsing of Sim Hours deliver payloads (schemas are UNVERIFIED).

Raw payloads are always persisted by the front door before parsing.  These
helpers only extract fields; when required fields are missing the caller
returns ``deferred`` / ``ignored`` rather than fabricating values.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable


def find_value(payload: Any, key_names: Iterable[str], *, max_nodes: int = 400) -> Any:
    """Breadth-first tolerant lookup of the first scalar value for any key."""
    wanted = {key.lower() for key in key_names}
    queue: list[Any] = [payload]
    seen = 0
    while queue and seen < max_nodes:
        current = queue.pop(0)
        seen += 1
        if isinstance(current, dict):
            for key, value in current.items():
                if str(key).lower() in wanted and value is not None and not isinstance(
                    value, (dict, list)
                ):
                    return value
            for value in current.values():
                if isinstance(value, dict):
                    queue.append(value)
                elif isinstance(value, list) and len(value) <= 50:
                    queue.extend(item for item in value if isinstance(item, dict))
    return None


def find_dict(payload: Any, key_names: Iterable[str], *, max_nodes: int = 200) -> dict[str, Any] | None:
    """Find a nested dict under one of ``key_names`` (e.g. ``contact``/``from``)."""
    wanted = {key.lower() for key in key_names}
    queue: list[Any] = [payload]
    seen = 0
    while queue and seen < max_nodes:
        current = queue.pop(0)
        seen += 1
        if not isinstance(current, dict):
            continue
        for key, value in current.items():
            if str(key).lower() in wanted and isinstance(value, dict):
                return value
        for value in current.values():
            if isinstance(value, dict):
                queue.append(value)
    return None


def parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str) and value.strip():
        parsed = parse_iso(value.strip())
        if parsed is not None:
            return parsed
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def parse_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def ensure_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _contact_from_object(obj: dict[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(obj, dict):
        return None, None
    contact_id = None
    for key in ("contact_id", "contactId", "id"):
        value = obj.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            contact_id = str(value).strip()
            break
    email = None
    for key in ("email", "email_address", "emailAddress", "address"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            email = value.strip()
            break
    return contact_id, email


def extract_mail_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract mail.received fields from an unknown payload shape."""
    contact_id = None
    email = None
    contact_obj = find_dict(payload, ("contact", "sender", "from", "author", "recipient"))
    if contact_obj is not None:
        contact_id, email = _contact_from_object(contact_obj)
    if contact_id is None:
        raw = find_value(
            payload,
            (
                "contact_id",
                "contactId",
                "recipient_contact_id",
                "to_contact_id",
                "sender_contact_id",
            ),
        )
        if raw is not None and str(raw).strip():
            contact_id = str(raw).strip()
    if email is None:
        raw_email = find_value(
            payload,
            (
                "from_email",
                "sender_email",
                "contact_email",
                "reply_to",
                "from_address",
                "email",
                "address",
            ),
        )
        if isinstance(raw_email, str) and raw_email.strip():
            email = raw_email.strip()
    prospect_id = find_value(
        payload, ("prospect_id", "prospectId", "team_id", "teamId")
    )
    prospect_id = str(prospect_id).strip() if prospect_id is not None and str(prospect_id).strip() else None

    subject = None
    raw_subject = find_value(payload, ("subject", "title"))
    if raw_subject is not None:
        subject = str(raw_subject)
    text = None
    for key_group in (
        ("text", "plain_text", "body_text", "bodyText"),
        ("body", "content", "snippet", "html"),
        ("message", "message_body"),
    ):
        raw_text = find_value(payload, key_group)
        if isinstance(raw_text, str) and raw_text.strip():
            text = raw_text
            break
    if text is None:
        text = ""
    thread_id = find_value(payload, ("thread_id", "threadId", "thread"))
    thread_id = str(thread_id) if thread_id is not None and str(thread_id).strip() else None

    raw_type = find_value(payload, ("type", "event_type", "intent"))
    mail_type = "reply"
    if isinstance(raw_type, str):
        lowered = raw_type.strip().lower()
        if lowered in {
            "opt_out",
            "opt-out",
            "unsubscribe",
            "unsubscribed",
            "optout",
        }:
            mail_type = "opt_out"
        elif lowered in {"ambiguous_opt_out", "ambiguous-opt-out"}:
            mail_type = "ambiguous_opt_out"
        elif lowered in {"bounce", "bounced"}:
            mail_type = "bounce"
        elif lowered in {"new_prospect", "new-prospect"}:
            mail_type = "new_prospect"
        elif lowered in {"reply", "inbound", "mail", "received", "message"}:
            mail_type = "reply"
    if mail_type == "reply" and (payload.get("bounce") is True or payload.get("bounced") is True):
        mail_type = "bounce"
    received_at = parse_datetime(
        find_value(
            payload,
            (
                "received_at",
                "receivedAt",
                "sent_at",
                "sentAt",
                "timestamp",
                "created_at",
                "date",
                "at",
            ),
        )
    )
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    metadata = dict(metadata)
    product_id = find_value(payload, ("product_id", "productId"))
    if product_id is not None and not metadata.get("product_id"):
        metadata["product_id"] = str(product_id)
    return {
        "contact_id": contact_id,
        "email": email,
        "prospect_id": prospect_id,
        "subject": subject,
        "text": text,
        "thread_id": thread_id,
        "type": mail_type,
        "received_at": received_at,
        "metadata": metadata,
    }


def extract_approval_fields(payload: dict[str, Any]) -> dict[str, Any]:
    approval_obj = find_dict(payload, ("approval", "decision", "data"))
    sources = [payload] + ([approval_obj] if approval_obj else [])

    def pick(keys: Iterable[str]) -> Any:
        for source in sources:
            value = find_value(source, keys)
            if value is not None:
                return value
        return None

    approval_id = pick(("approval_id", "approvalId"))
    if approval_id is None and approval_obj is not None:
        raw = approval_obj.get("id")
        if raw is not None:
            approval_id = raw
    decision = pick(("decision", "outcome", "verdict", "status"))
    approved = None
    for source in sources:
        for key in ("approved", "is_approved", "isApproved"):
            if key in source and isinstance(source[key], bool):
                approved = source[key]
                break
        if approved is not None:
            break
    payload_hash = pick(("payload_hash", "payloadHash"))
    registry_version = pick(("registry_version", "registryVersion"))
    revision = pick(("revision", "action_revision"))
    action_id = pick(("action_id", "actionId"))
    reason = pick(("reason", "note", "comment"))
    notification_id = pick(
        ("notification_id", "notificationId", "request_id", "requestId", "queue_id", "queueId")
    )
    idempotency_key = pick(("idempotency_key", "idempotencyKey", "request_key", "requestKey"))
    return {
        "approval_id": str(approval_id).strip() if approval_id is not None and str(approval_id).strip() else None,
        "decision": str(decision).strip().lower() if isinstance(decision, str) else None,
        "approved": approved,
        "payload_hash": str(payload_hash) if payload_hash is not None else None,
        "registry_version": str(registry_version) if registry_version is not None else None,
        "revision": revision,
        "action_id": str(action_id) if action_id is not None else None,
        "notification_id": str(notification_id).strip()
        if notification_id is not None and str(notification_id).strip()
        else None,
        "idempotency_key": str(idempotency_key).strip()
        if idempotency_key is not None and str(idempotency_key).strip()
        else None,
        "reason": str(reason) if reason is not None else "",
    }


def extract_owner_changes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("changes", "updates", "commands", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            return [value]
    nested = find_dict(payload, ("owner", "product", "rule"))
    if nested is not None:
        for key in ("changes", "updates"):
            value = nested.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                return [value]
    if any(
        key in payload
        for key in (
            "type",
            "kind",
            "change_type",
            "price_credits",
            "new_price_credits",
            "rule_id",
        )
    ):
        return [payload]
    return []


def parse_price_change(item: dict[str, Any]) -> dict[str, Any] | None:
    product_id = find_value(item, ("product_id", "productId"))
    if product_id is None:
        product = find_dict(item, ("product",))
        if product is not None:
            product_id = product.get("product_id") or product.get("id")
    price = find_value(
        item,
        (
            "price_credits",
            "new_price_credits",
            "price",
            "new_price",
            "list_price_credits",
        ),
    )
    if product_id is None or price is None:
        return None
    try:
        price_int = int(price)
    except (TypeError, ValueError):
        return None
    if price_int <= 0:
        return None
    reason = find_value(item, ("change_reason", "reason", "note", "rationale"))
    return {
        "product_id": str(product_id),
        "price_credits": price_int,
        "change_reason": str(reason) if reason is not None else "simhours_owner_changed",
    }


def parse_rule_change(item: dict[str, Any]) -> dict[str, Any] | None:
    rule_id = find_value(item, ("rule_id", "ruleId"))
    text = find_value(item, ("text", "rule_text", "rule", "value", "body"))
    if rule_id is None or not isinstance(text, str) or not text.strip():
        return None
    scope = find_value(item, ("scope",))
    rationale = find_value(item, ("rationale", "reason", "change_reason", "note"))
    return {
        "rule_id": str(rule_id),
        "text": text.strip(),
        "scope": str(scope) if scope is not None and str(scope).strip() else "business",
        "rationale": str(rationale) if rationale is not None else "simhours_owner_changed",
    }
