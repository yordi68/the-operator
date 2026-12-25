"""HTTP adapters for the Sim Hours Operator contract surfaces.

Endpoint path templates are configurable because the assignment's live
contract page is authoritative; defaults match the sanitized local contract
fixtures used by the Phase 4 transport tests. Adapters validate every response
against the typed wire contracts and preserve idempotency keys on mutating
requests.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from ..contracts.adapters import (
    BookingResult,
    CalendarRequest,
    MailMessage,
    OrderRequest,
    OrderResult,
    OrderStatus,
    OwnerNotification,
    PipelineUpdate,
    SendResult,
    StakeholderQuestion,
)
from ..contracts.common import ensure_utc
from ..contracts.events import InboundEvent
from .errors import AdapterRejected, AmbiguousEffectError, LookupIndeterminate
from .http_client import JsonHttpClient

DEFAULT_SIMHOURS_PATHS: dict[str, str] = {
    "clock": "/v1/clock",
    "contract": "/v1/contract",
    "events": "/v1/events",
    "event_ack": "/v1/events/{event_id}/ack",
    "mail_send": "/v1/mail/messages",
    "mail_lookup": "/v1/mail/messages/{idempotency_key}",
    "calendar_book": "/v1/calendar/bookings",
    "calendar_lookup": "/v1/calendar/bookings/{idempotency_key}",
    "pipeline_project": "/v1/pipeline/updates",
    "pipeline_lookup": "/v1/pipeline/updates/{idempotency_key}",
    "approvals_notify": "/v1/approvals/notifications",
    "approvals_lookup": "/v1/approvals/notifications/{idempotency_key}",
    "stakeholders_ask": "/v1/stakeholders/questions",
    "stakeholders_lookup": "/v1/stakeholders/questions/{idempotency_key}",
    "market_delivery_submit": "/v1/market/orders",
    "market_delivery_status": "/v1/market/orders/{order_id}",
}


class RemoteClock:
    """Cached market clock synchronised explicitly from the Operator contract.

    ``now()`` never performs network I/O so service code can call it inside
    SQLite transactions safely. Callers refresh via ``sync()`` before
    significant operations (application startup, heartbeat ticks, smoke).
    """

    def __init__(self, client: JsonHttpClient, fallback: datetime | None = None) -> None:
        self.client = client
        self._now = ensure_utc(fallback or datetime.now(timezone.utc))
        self.synced = False
        self.last_error: str | None = None

    def sync(self) -> datetime:
        data = self.client.request(
            "GET", self.client.path("clock"), mode="read"
        )
        raw: Any = data
        if isinstance(data, dict):
            raw = (
                data.get("now")
                or data.get("time")
                or data.get("current_time")
                or data.get("datetime")
            )
            if isinstance(raw, dict):
                raw = raw.get("now") or raw.get("time") or raw.get("iso")
        if not isinstance(raw, str) or not raw.strip():
            raise AdapterRejected("clock_response_missing_now")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AdapterRejected("clock_response_invalid_timestamp") from exc
        self._now = ensure_utc(parsed)
        self.synced = True
        self.last_error = None
        return self._now

    def now(self) -> datetime:
        return self._now

    def restore(self, value: datetime | str) -> datetime:
        """Restore or keep the newest of the world clock and a persisted value."""
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        )
        parsed = ensure_utc(parsed)
        if parsed > self._now:
            self._now = parsed
        return self._now


class SimHoursEventsAdapter:
    def __init__(self, client: JsonHttpClient, *, source: str = "simhours_market") -> None:
        self.client = client
        self.source = source

    def list_events(
        self, *, after: str | None = None, limit: int = 100
    ) -> list[InboundEvent]:
        params: dict[str, Any] = {"limit": int(limit)}
        if after:
            params["after"] = after
        data = self.client.request(
            "GET", self.client.path("events"), params=params, mode="read"
        )
        items = data.get("events") if isinstance(data, dict) else data
        if items is None:
            items = []
        if not isinstance(items, list):
            raise AdapterRejected("events_response_not_a_list")
        result: list[InboundEvent] = []
        for item in items:
            if not isinstance(item, dict):
                raise AdapterRejected("event_item_not_an_object")
            raw = dict(item)
            # The adapter owns source identity; event bodies cannot override it.
            raw["source"] = self.source
            try:
                result.append(InboundEvent.model_validate(raw))
            except Exception as exc:  # noqa: BLE001
                raise AdapterRejected("event_contract_validation_failed") from exc
        return result

    def ack_event(self, event_id: str) -> dict[str, Any]:
        data = self.client.request(
            "POST",
            self.client.path("event_ack", event_id=event_id),
            json_body={"event_id": event_id},
            idempotency_key=event_id,
            mode="mutation",
        )
        return data if isinstance(data, dict) else {"acknowledged": True}


class SimHoursMailAdapter:
    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client
        self.effect_count = 0

    def send(self, message: MailMessage) -> SendResult:
        data = self.client.request(
            "POST",
            self.client.path("mail_send"),
            json_body=message.model_dump(mode="json"),
            idempotency_key=message.idempotency_key,
            mode="mutation",
        )
        try:
            result = SendResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001 - accepted but malformed response
            raise AmbiguousEffectError("invalid_mail_send_response") from exc
        if not result.duplicate:
            self.effect_count += 1
        return result

    def lookup(self, idempotency_key: str) -> SendResult | None:
        data = self.client.request(
            "GET",
            self.client.path("mail_lookup", idempotency_key=idempotency_key),
            mode="lookup",
            allow_404=True,
        )
        if data is None:
            return None
        try:
            return SendResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_mail_lookup_response") from exc


class SimHoursCalendarAdapter:
    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client
        self.effect_count = 0

    def book(self, request: CalendarRequest) -> BookingResult:
        data = self.client.request(
            "POST",
            self.client.path("calendar_book"),
            json_body=request.model_dump(mode="json"),
            idempotency_key=request.idempotency_key,
            mode="mutation",
        )
        try:
            result = BookingResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_calendar_book_response") from exc
        if getattr(result, "duplicate", False) is False:
            self.effect_count += 1
        return result

    def lookup(self, idempotency_key: str) -> BookingResult | None:
        data = self.client.request(
            "GET",
            self.client.path("calendar_lookup", idempotency_key=idempotency_key),
            mode="lookup",
            allow_404=True,
        )
        if data is None:
            return None
        try:
            return BookingResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_calendar_lookup_response") from exc

    @staticmethod
    def next_business_slots(
        after: datetime | None = None, count: int = 3
    ) -> list[datetime]:
        """Candidate weekdays offered to the booking agent.

        The contract does not expose a verified availability read in the local
        fixture; candidates are deterministic next weekdays and the real
        booking call remains authoritative.
        """
        base = ensure_utc(after or datetime.now(timezone.utc))
        slots: list[datetime] = []
        day = base.replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1)
        while len(slots) < count:
            if day.weekday() < 5 and day > base:
                slots.append(day)
            day = day + timedelta(days=1)
        return slots


class SimHoursPipelineAdapter:
    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client
        self.effect_count = 0

    def project(self, update: PipelineUpdate) -> dict[str, Any]:
        data = self.client.request(
            "POST",
            self.client.path("pipeline_project"),
            json_body=update.model_dump(mode="json"),
            idempotency_key=update.idempotency_key,
            mode="mutation",
        )
        if not isinstance(data, dict):
            raise AmbiguousEffectError("invalid_pipeline_project_response")
        if not data.get("duplicate"):
            self.effect_count += 1
        data.setdefault("idempotency_key", update.idempotency_key)
        data.setdefault("opportunity_id", update.opportunity_id)
        return data

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        data = self.client.request(
            "GET",
            self.client.path("pipeline_lookup", idempotency_key=idempotency_key),
            mode="lookup",
            allow_404=True,
        )
        if data is None:
            return None
        if not isinstance(data, dict):
            raise LookupIndeterminate("invalid_pipeline_lookup_response")
        return data


class SimHoursApprovalsAdapter:
    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client
        self.effect_count = 0

    def notify(self, notification: OwnerNotification) -> dict[str, Any]:
        data = self.client.request(
            "POST",
            self.client.path("approvals_notify"),
            json_body=notification.model_dump(mode="json"),
            idempotency_key=notification.idempotency_key,
            mode="mutation",
        )
        if not isinstance(data, dict):
            raise AmbiguousEffectError("invalid_approvals_notify_response")
        if not data.get("duplicate"):
            self.effect_count += 1
        data.setdefault("idempotency_key", notification.idempotency_key)
        return data

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        data = self.client.request(
            "GET",
            self.client.path("approvals_lookup", idempotency_key=idempotency_key),
            mode="lookup",
            allow_404=True,
        )
        if data is not None and not isinstance(data, dict):
            raise LookupIndeterminate("invalid_approvals_lookup_response")
        return data


class SimHoursStakeholderAdapter:
    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client
        self.effect_count = 0

    def ask(self, question: StakeholderQuestion) -> dict[str, Any]:
        data = self.client.request(
            "POST",
            self.client.path("stakeholders_ask"),
            json_body=question.model_dump(mode="json"),
            idempotency_key=question.idempotency_key,
            mode="mutation",
        )
        if not isinstance(data, dict):
            raise AmbiguousEffectError("invalid_stakeholder_ask_response")
        if not data.get("duplicate"):
            self.effect_count += 1
        data.setdefault("idempotency_key", question.idempotency_key)
        return data

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        data = self.client.request(
            "GET",
            self.client.path("stakeholders_lookup", idempotency_key=idempotency_key),
            mode="lookup",
            allow_404=True,
        )
        if data is not None and not isinstance(data, dict):
            raise LookupIndeterminate("invalid_stakeholder_lookup_response")
        return data


class SimHoursMarketDeliveryAdapter:
    """Market delivery channel backed by the Sim Hours Operator contract."""

    adapter_name = "simhours_market_v1"

    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client
        self.effect_count = 0

    def submit_order(self, request: OrderRequest) -> OrderResult:
        if request.delivery_channel != self.adapter_name:
            raise AdapterRejected(
                f"delivery_channel_mismatch:{request.delivery_channel}!={self.adapter_name}"
            )
        data = self.client.request(
            "POST",
            self.client.path("market_delivery_submit"),
            json_body=request.model_dump(mode="json"),
            idempotency_key=request.order_id,
            mode="mutation",
        )
        try:
            result = OrderResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_market_delivery_response") from exc
        if not result.duplicate:
            self.effect_count += 1
        return result

    def order_status(self, order_id: str) -> OrderStatus | None:
        data = self.client.request(
            "GET",
            self.client.path("market_delivery_status", order_id=order_id),
            mode="lookup",
            allow_404=True,
        )
        if data is None:
            return None
        if isinstance(data, dict) and "updated_at" not in data and "accepted_at" in data:
            data = {**data, "updated_at": data["accepted_at"]}
        try:
            return OrderStatus.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_market_delivery_status_response") from exc


class SimHoursContractSmoke:
    """Read-only contract probes used by the opt-in smoke command."""

    def __init__(self, client: JsonHttpClient) -> None:
        self.client = client

    def contract_info(self) -> dict[str, Any]:
        data = self.client.request(
            "GET", self.client.path("contract"), mode="read", allow_404=True
        )
        if data is None:
            return {"supported": False}
        if not isinstance(data, dict):
            raise AdapterRejected("contract_info_not_an_object")
        return {"supported": True, "contract": data}


def build_simhours_client(
    *,
    base_url: str,
    api_key: str,
    timeout: float = 10.0,
    transport: Any = None,
    paths: Mapping[str, str] | None = None,
) -> JsonHttpClient:
    merged = dict(DEFAULT_SIMHOURS_PATHS)
    if paths:
        merged.update(paths)
    return JsonHttpClient(
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
        transport=transport,
        paths=merged,
        source="simhours_operator",
    )
