"""Adapters over the WorldClient port matching ``contracts/adapters.py``.

Every tool name and argument shape is UNVERIFIED until a practice run captures
``<artifact_dir>/simhours/world-tools-<run_id>.json``.  All argument building
lives in ``world_mapping.py``.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from ..adapters.errors import (
    AdapterUnavailable,
    AmbiguousEffectError,
    LookupIndeterminate,
)
from ..adapters.external import DeliveryRouter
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
from ..contracts.common import TraceKind, ensure_utc
from ..persistence.db import parse_iso
from . import world_mapping as mapping
from .world_client import WorldClient, WorldMCPTransport


class WorldClock:
    """Settable clock driven by Sim Hours ``virtual_now``; never moves backwards."""

    def __init__(self, initial: datetime | str | None = None) -> None:
        self._lock = threading.RLock()
        self._authoritative = initial is not None
        self._now = ensure_utc(
            initial
            if isinstance(initial, datetime)
            else (parse_iso(initial) if isinstance(initial, str) else None)
            or datetime.now(timezone.utc)
        )

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def set_now(self, value: datetime | str) -> datetime:
        parsed = (
            value
            if isinstance(value, datetime)
            else parse_iso(str(value))
        )
        if parsed is None:
            raise ValueError("invalid virtual_now")
        parsed = ensure_utc(parsed)
        with self._lock:
            self._authoritative = True
            if parsed > self._now:
                self._now = parsed
            return self._now

    def set(self, value: datetime | str) -> datetime:
        """Take a new run's time, or a persisted one, even if it is earlier."""
        parsed = value if isinstance(value, datetime) else parse_iso(str(value))
        if parsed is None:
            raise ValueError("invalid virtual_now")
        with self._lock:
            self._authoritative = True
            self._now = ensure_utc(parsed)
            return self._now

    def restore(self, value: datetime | str) -> datetime:
        """Restore a persisted market clock after a restart.

        Before the first world-supplied ``virtual_now`` the default wall-time
        seed is not authoritative, so a persisted earlier simulated time wins.
        """
        parsed = value if isinstance(value, datetime) else parse_iso(str(value))
        if parsed is None:
            raise ValueError("invalid stored clock")
        parsed = ensure_utc(parsed)
        with self._lock:
            if not self._authoritative or parsed > self._now:
                self._now = parsed
            self._authoritative = True
            return self._now


class WorldMailAdapter:
    service_name = "mail"

    def __init__(self, client: WorldClient, clock: Any) -> None:
        self.client = client
        self.clock = clock
        self.effect_count = 0
        self._lock = threading.RLock()

    def send(self, message: MailMessage) -> SendResult:
        raw = self.client.call("mail_send", mapping.build_mail_send_args(message))
        try:
            parsed = mapping.parse_mail_send(raw, message, self.clock.now())
            result = SendResult.model_validate(parsed)
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - accepted but malformed response
            raise AmbiguousEffectError("invalid_mail_send_response") from exc
        if not result.duplicate:
            with self._lock:
                self.effect_count += 1
        return result

    def lookup(self, idempotency_key: str) -> SendResult | None:
        raw = self.client.call(
            "mail_lookup",
            mapping.build_lookup_args(idempotency_key),
            purpose="lookup",
        )
        try:
            parsed = mapping.parse_mail_lookup(raw, idempotency_key)
            return SendResult.model_validate(parsed) if parsed is not None else None
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_mail_lookup_response") from exc


class WorldCalendarAdapter:
    service_name = "calendar"

    def __init__(self, client: WorldClient, clock: Any) -> None:
        self.client = client
        self.clock = clock
        self.effect_count = 0
        self._lock = threading.RLock()

    def book(self, request: CalendarRequest) -> BookingResult:
        raw = self.client.call("calendar_book", mapping.build_calendar_book_args(request))
        try:
            parsed = mapping.parse_calendar_book(raw, request, self.clock.now())
            result = BookingResult.model_validate(parsed)
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_calendar_book_response") from exc
        if not getattr(result, "duplicate", False):
            with self._lock:
                self.effect_count += 1
        return result

    def lookup(self, idempotency_key: str) -> BookingResult | None:
        raw = self.client.call(
            "calendar_lookup",
            mapping.build_lookup_args(idempotency_key),
            purpose="lookup",
        )
        try:
            parsed = mapping.parse_calendar_lookup(raw, idempotency_key)
            return BookingResult.model_validate(parsed) if parsed is not None else None
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_calendar_lookup_response") from exc

    def next_business_slots(self, after: datetime | None = None, count: int = 3) -> list[datetime]:
        base = ensure_utc(after or self.clock.now())
        if self.client.tool_available("calendar_slots"):
            try:
                raw = self.client.call(
                    "calendar_slots",
                    mapping.build_calendar_slots_args(base, count),
                    purpose="read",
                )
                slots = [slot for slot in mapping.parse_calendar_slots(raw) if slot > base]
                if slots:
                    return slots[:count]
            except Exception:  # noqa: BLE001 - fall back to deterministic weekdays
                pass
        slots: list[datetime] = []
        day = base.replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1)
        while len(slots) < count:
            if day.weekday() < 5 and day > base:
                slots.append(day)
            day = day + timedelta(days=1)
        return slots[:count]


class WorldPipelineAdapter:
    service_name = "pipeline"

    def __init__(self, client: WorldClient, clock: Any) -> None:
        self.client = client
        self.clock = clock
        self.effect_count = 0

    def project(self, update: PipelineUpdate) -> dict[str, Any]:
        raw = self.client.call(
            "pipeline_project", mapping.build_pipeline_project_args(update)
        )
        try:
            parsed = mapping.parse_pipeline_project(raw, update, self.clock.now())
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_pipeline_project_response") from exc
        if not parsed.get("duplicate"):
            self.effect_count += 1
        return {
            **parsed,
            "projected_at": parsed["projected_at"].isoformat()
            if isinstance(parsed.get("projected_at"), datetime)
            else parsed.get("projected_at"),
        }

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        raw = self.client.call(
            "pipeline_lookup",
            mapping.build_lookup_args(idempotency_key),
            purpose="lookup",
        )
        try:
            parsed = mapping.parse_pipeline_lookup(raw, idempotency_key)
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_pipeline_lookup_response") from exc
        if parsed is None:
            return None
        if isinstance(parsed.get("projected_at"), datetime):
            parsed["projected_at"] = parsed["projected_at"].isoformat()
        return parsed


class WorldApprovalsAdapter:
    service_name = "approvals"

    def __init__(self, client: WorldClient, clock: Any) -> None:
        self.client = client
        self.clock = clock
        self.effect_count = 0

    def notify(self, notification: OwnerNotification) -> dict[str, Any]:
        raw = self.client.call(
            "approvals_notify", mapping.build_owner_notify_args(notification)
        )
        try:
            parsed = mapping.parse_owner_notify(raw, notification, self.clock.now())
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_owner_notify_response") from exc
        if not parsed.get("duplicate"):
            self.effect_count += 1
        if isinstance(parsed.get("notified_at"), datetime):
            parsed["notified_at"] = parsed["notified_at"].isoformat()
        return parsed

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        raw = self.client.call(
            "approvals_lookup",
            mapping.build_lookup_args(idempotency_key),
            purpose="lookup",
        )
        try:
            parsed = mapping.parse_notification_lookup(
                raw, idempotency_key, "approvals"
            )
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_approvals_lookup_response") from exc
        if parsed is None:
            return None
        if isinstance(parsed.get("notified_at"), datetime):
            parsed["notified_at"] = parsed["notified_at"].isoformat()
        return parsed


class WorldStakeholderAdapter:
    service_name = "stakeholders"

    def __init__(self, client: WorldClient, clock: Any) -> None:
        self.client = client
        self.clock = clock
        self.effect_count = 0

    def ask(self, question: StakeholderQuestion) -> dict[str, Any]:
        raw = self.client.call(
            "stakeholders_ask", mapping.build_stakeholder_ask_args(question)
        )
        try:
            parsed = mapping.parse_stakeholder_ask(raw, question, self.clock.now())
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_stakeholder_ask_response") from exc
        if not parsed.get("duplicate"):
            self.effect_count += 1
        if isinstance(parsed.get("asked_at"), datetime):
            parsed["asked_at"] = parsed["asked_at"].isoformat()
        return parsed

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        raw = self.client.call(
            "stakeholders_lookup",
            mapping.build_lookup_args(idempotency_key),
            purpose="lookup",
        )
        try:
            parsed = mapping.parse_notification_lookup(
                raw, idempotency_key, "stakeholders"
            )
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_stakeholders_lookup_response") from exc
        if parsed is None:
            return None
        if isinstance(parsed.get("asked_at"), datetime):
            parsed["asked_at"] = parsed["asked_at"].isoformat()
        return parsed


class WorldDeliveryAdapter:
    service_name = "delivery"
    adapter_name = "simhours_market_v1"

    def __init__(self, client: WorldClient, clock: Any) -> None:
        self.client = client
        self.clock = clock
        self.effect_count = 0

    def submit_order(self, request: OrderRequest) -> OrderResult:
        raw = self.client.call(
            "delivery_submit", mapping.build_delivery_submit_args(request)
        )
        try:
            parsed = mapping.parse_delivery_submit(raw, request, self.clock.now())
            result = OrderResult.model_validate(parsed)
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousEffectError("invalid_delivery_submit_response") from exc
        if not result.duplicate:
            self.effect_count += 1
        return result

    def order_status(self, order_id: str) -> OrderStatus | None:
        raw = self.client.call(
            "delivery_status",
            mapping.build_delivery_status_args(order_id),
            purpose="lookup",
        )
        try:
            parsed = mapping.parse_delivery_status(raw, order_id)
            return OrderStatus.model_validate(parsed) if parsed is not None else None
        except AdapterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_delivery_status_response") from exc


class WorldServices:
    """Service container matching ``FakeServices`` for the Sim Hours MCP world."""

    def __init__(
        self,
        *,
        clock: Any = None,
        tool_map: Mapping[str, str] | None = None,
        trace_callback: Callable[[TraceKind | str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.clock = clock or WorldClock()
        self.world_client = WorldClient(tool_map=tool_map, trace_callback=trace_callback)
        self.mail = WorldMailAdapter(self.world_client, self.clock)
        self.calendar = WorldCalendarAdapter(self.world_client, self.clock)
        self.pipeline = WorldPipelineAdapter(self.world_client, self.clock)
        self.approvals = WorldApprovalsAdapter(self.world_client, self.clock)
        self.stakeholders = WorldStakeholderAdapter(self.world_client, self.clock)
        self.delivery_port = WorldDeliveryAdapter(self.world_client, self.clock)
        self.delivery_channels: dict[str, Any] = {
            "simhours_market_v1": self.delivery_port,
            "forge_factory_v1": self.delivery_port,
        }
        self.delivery = DeliveryRouter(
            self.delivery_channels, default_channel="simhours_market_v1"
        )
        self._transport: WorldMCPTransport | None = None

    def bind_world(
        self,
        transport: WorldMCPTransport | None,
        tools: list[dict[str, Any]] | None,
    ) -> None:
        old = self._transport
        self._transport = transport
        self.world_client.bind(transport, tools)
        if old is not None and old is not transport:
            old.close()

    def set_trace_callback(
        self, callback: Callable[[TraceKind | str, dict[str, Any]], None] | None
    ) -> None:
        self.world_client.trace_callback = callback

    def set_stop_check(self, fn: Callable[[], bool] | None) -> None:
        self.world_client.set_stop_check(fn)

    def block_writes(self) -> None:
        self.world_client.block_writes()

    def unblock_writes(self) -> None:
        self.world_client.unblock_writes()

    def effect_counts(self) -> dict[str, int]:
        return {
            "mail": int(self.mail.effect_count),
            "calendar": int(self.calendar.effect_count),
            "pipeline": int(self.pipeline.effect_count),
            "approvals": int(self.approvals.effect_count),
            "stakeholders": int(self.stakeholders.effect_count),
            "delivery": int(self.delivery_port.effect_count),
        }

    def close(self) -> None:
        transport = self._transport
        self._transport = None
        if transport is not None:
            transport.close()


def build_world_services(
    settings: Any,
    *,
    clock: Any = None,
    trace_callback: Callable[[TraceKind | str, dict[str, Any]], None] | None = None,
) -> WorldServices:
    tool_map = getattr(settings, "world_tools", None) or getattr(settings, "extra", {}).get(
        "simhours_world_tools"
    )
    return WorldServices(clock=clock, tool_map=tool_map, trace_callback=trace_callback)
