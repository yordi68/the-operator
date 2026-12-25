"""Synthetic, fault-injectable local service adapters.

Every fake records invocation counts, creates stable provider references and stores
effects by idempotency key so tests can prove exactly-once behavior and reconcile
after response loss.
"""
from __future__ import annotations

import threading
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any, Callable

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
from ..contracts.common import FaultMode
from ..core.clock import DeterministicClock
from .errors import (
    AdapterRejected,
    AdapterUnavailable,
    AmbiguousEffectError,
    LookupIndeterminate,
    LookupUnavailable,
)


class _FaultMixin:
    service_name = "fake"

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        self.clock = clock or DeterministicClock()
        self.calls: list[dict[str, Any]] = []
        self._faults: dict[str, deque[FaultMode]] = defaultdict(deque)
        self._lock = threading.RLock()
        self._counter = 0

    def program_fault(self, method: str, mode: FaultMode | str, count: int = 1) -> None:
        mode = FaultMode(mode) if isinstance(mode, str) else mode
        with self._lock:
            for _ in range(count):
                self._faults[method].append(mode)

    def _next_fault(self, method: str) -> FaultMode:
        with self._lock:
            queue = self._faults.get(method)
            if queue:
                return queue.popleft()
        return FaultMode.SUCCEED

    def _record(self, method: str, **fields: Any) -> None:
        with self._lock:
            self.calls.append({"method": method, "at": self.clock.now().isoformat(), **fields})

    def _next_ref(self, prefix: str) -> str:
        with self._lock:
            self._counter += 1
            return f"{prefix}-{self._counter:06d}"

    def method_counts(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        with self._lock:
            for call in self.calls:
                counts[call["method"]] += 1
        return dict(counts)

    def reset_calls(self) -> None:
        with self._lock:
            self.calls.clear()


class FakeMailAdapter(_FaultMixin):
    service_name = "mail"

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        super().__init__(clock)
        self.messages: dict[str, dict[str, Any]] = {}
        self.accept_listeners: list[Callable[[dict[str, Any]], None]] = []

    def send(self, message: MailMessage) -> SendResult:
        self._record("send", idempotency_key=message.idempotency_key, to=message.contact_id)
        fault = self._next_fault("send")
        if fault == FaultMode.FAIL_BEFORE_ACCEPT:
            raise AdapterUnavailable("mail provider unavailable before acceptance")
        with self._lock:
            existing = self.messages.get(message.idempotency_key)
            if existing is not None:
                return SendResult(
                    provider_ref=existing["provider_ref"],
                    idempotency_key=message.idempotency_key,
                    accepted_at=existing["accepted_at"],
                    duplicate=True,
                )
            ref = self._next_ref("mail")
            record = {
                "provider_ref": ref,
                "idempotency_key": message.idempotency_key,
                "to": message.contact_id,
                "to_address": message.to_address,
                "subject": message.subject,
                "body": message.body,
                "action_type": message.action_type,
                "operation_id": message.operation_id,
                "prospect_id": message.prospect_id,
                "action_id": message.action_id,
                "metadata": dict(message.metadata),
                "accepted_at": self.clock.now(),
            }
            self.messages[message.idempotency_key] = record
        if fault == FaultMode.LOSE_RESPONSE_AFTER_ACCEPT:
            raise AmbiguousEffectError("mail response lost after acceptance", provider_ref=ref)
        for listener in list(self.accept_listeners):
            listener(dict(record))
        return SendResult(
            provider_ref=ref,
            idempotency_key=message.idempotency_key,
            accepted_at=record["accepted_at"],
        )

    def lookup(self, idempotency_key: str) -> SendResult | None:
        self._record("lookup", idempotency_key=idempotency_key)
        fault = self._next_fault("lookup")
        if fault == FaultMode.FAIL_LOOKUP:
            raise LookupUnavailable("mail lookup unavailable")
        if fault == FaultMode.INDETERMINATE_LOOKUP:
            raise LookupIndeterminate("mail lookup indeterminate")
        with self._lock:
            record = self.messages.get(idempotency_key)
        if record is None:
            return None
        return SendResult(
            provider_ref=record["provider_ref"],
            idempotency_key=idempotency_key,
            accepted_at=record["accepted_at"],
        )

    @property
    def effect_count(self) -> int:
        with self._lock:
            return len(self.messages)

    def messages_to(self, contact_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [m for m in self.messages.values() if m["to"] == contact_id]


class FakeCalendarAdapter(_FaultMixin):
    service_name = "calendar"

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        super().__init__(clock)
        self.bookings: dict[str, dict[str, Any]] = {}

    def book(self, request: CalendarRequest) -> BookingResult:
        self._record("book", idempotency_key=request.idempotency_key, slot=request.slot.isoformat())
        fault = self._next_fault("book")
        if fault == FaultMode.FAIL_BEFORE_ACCEPT:
            raise AdapterUnavailable("calendar provider unavailable before acceptance")
        with self._lock:
            existing = self.bookings.get(request.idempotency_key)
            if existing is not None:
                return BookingResult(
                    provider_ref=existing["provider_ref"],
                    idempotency_key=request.idempotency_key,
                    slot=existing["slot"],
                    status=existing["status"],
                    confirmed_at=existing["confirmed_at"],
                )
            ref = self._next_ref("cal")
            record = {
                "provider_ref": ref,
                "idempotency_key": request.idempotency_key,
                "slot": request.slot,
                "contact_id": request.contact_id,
                "prospect_id": request.prospect_id,
                "purpose": request.purpose,
                "status": "confirmed",
                "confirmed_at": self.clock.now(),
            }
            self.bookings[request.idempotency_key] = record
        if fault == FaultMode.LOSE_RESPONSE_AFTER_ACCEPT:
            raise AmbiguousEffectError("calendar response lost after acceptance", provider_ref=ref)
        return BookingResult(
            provider_ref=ref,
            idempotency_key=request.idempotency_key,
            slot=record["slot"],
            status=record["status"],
            confirmed_at=record["confirmed_at"],
        )

    def lookup(self, idempotency_key: str) -> BookingResult | None:
        self._record("lookup", idempotency_key=idempotency_key)
        fault = self._next_fault("lookup")
        if fault == FaultMode.FAIL_LOOKUP:
            raise LookupUnavailable("calendar lookup unavailable")
        if fault == FaultMode.INDETERMINATE_LOOKUP:
            raise LookupIndeterminate("calendar lookup indeterminate")
        with self._lock:
            record = self.bookings.get(idempotency_key)
        if record is None:
            return None
        return BookingResult(
            provider_ref=record["provider_ref"],
            idempotency_key=idempotency_key,
            slot=record["slot"],
            status=record["status"],
            confirmed_at=record["confirmed_at"],
        )

    @property
    def effect_count(self) -> int:
        with self._lock:
            return len(self.bookings)

    def next_business_slots(self, after: datetime | None = None, count: int = 3) -> list[datetime]:
        base = after or self.clock.now()
        slots: list[datetime] = []
        day = base.replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1)
        while len(slots) < count:
            if day.weekday() < 5 and day > base:
                slots.append(day)
                day = day + timedelta(days=1)
            else:
                day = day + timedelta(days=1)
        return slots


class FakePipelineAdapter(_FaultMixin):
    service_name = "pipeline"

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        super().__init__(clock)
        self.updates: dict[str, dict[str, Any]] = {}
        self.by_opportunity: dict[str, dict[str, Any]] = {}

    def project(self, update: PipelineUpdate) -> dict[str, Any]:
        self._record("project", idempotency_key=update.idempotency_key, opportunity_id=update.opportunity_id)
        fault = self._next_fault("project")
        if fault == FaultMode.FAIL_BEFORE_ACCEPT:
            raise AdapterUnavailable("pipeline provider unavailable before acceptance")
        with self._lock:
            existing = self.updates.get(update.idempotency_key)
            if existing is not None:
                return {**existing, "duplicate": True}
            ref = self._next_ref("pipe")
            record = {
                "provider_ref": ref,
                "idempotency_key": update.idempotency_key,
                "opportunity_id": update.opportunity_id,
                "stage": update.stage,
                "outcome": update.outcome,
                "reason": update.reason,
                "metadata": dict(update.metadata),
                "projected_at": self.clock.now().isoformat(),
                "duplicate": False,
            }
            self.updates[update.idempotency_key] = record
            self.by_opportunity[update.opportunity_id] = record
        if fault == FaultMode.LOSE_RESPONSE_AFTER_ACCEPT:
            raise AmbiguousEffectError("pipeline response lost after acceptance", provider_ref=ref)
        return record

    def get(self, opportunity_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.by_opportunity.get(opportunity_id)

    @property
    def effect_count(self) -> int:
        with self._lock:
            return len(self.updates)


class FakeApprovalsAdapter(_FaultMixin):
    service_name = "approvals"

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        super().__init__(clock)
        self.notifications: dict[str, dict[str, Any]] = {}

    def notify(self, notification: OwnerNotification) -> dict[str, Any]:
        self._record("notify", idempotency_key=notification.idempotency_key, kind=notification.kind)
        fault = self._next_fault("notify")
        if fault == FaultMode.FAIL_BEFORE_ACCEPT:
            raise AdapterUnavailable("approvals channel unavailable")
        with self._lock:
            existing = self.notifications.get(notification.idempotency_key)
            if existing is not None:
                return {**existing, "duplicate": True}
            ref = self._next_ref("notice")
            record = {
                "provider_ref": ref,
                "idempotency_key": notification.idempotency_key,
                "kind": notification.kind,
                "title": notification.title,
                "body": notification.body,
                "action_id": notification.action_id,
                "metadata": dict(notification.metadata),
                "notified_at": self.clock.now().isoformat(),
                "duplicate": False,
            }
            self.notifications[notification.idempotency_key] = record
        if fault == FaultMode.LOSE_RESPONSE_AFTER_ACCEPT:
            raise AmbiguousEffectError("approvals response lost", provider_ref=ref)
        return record

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        self._record("lookup", idempotency_key=idempotency_key)
        fault = self._next_fault("lookup")
        if fault in (FaultMode.FAIL_LOOKUP, FaultMode.INDETERMINATE_LOOKUP):
            raise LookupUnavailable("approvals lookup unavailable")
        with self._lock:
            return self.notifications.get(idempotency_key)

    @property
    def effect_count(self) -> int:
        with self._lock:
            return len(self.notifications)


class FakeStakeholderAdapter(_FaultMixin):
    service_name = "stakeholders"

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        super().__init__(clock)
        self.questions: dict[str, dict[str, Any]] = {}

    def ask(self, question: StakeholderQuestion) -> dict[str, Any]:
        self._record("ask", idempotency_key=question.idempotency_key, stakeholder_id=question.stakeholder_id)
        fault = self._next_fault("ask")
        if fault == FaultMode.FAIL_BEFORE_ACCEPT:
            raise AdapterUnavailable("stakeholder channel unavailable")
        with self._lock:
            existing = self.questions.get(question.idempotency_key)
            if existing is not None:
                return {**existing, "duplicate": True}
            ref = self._next_ref("question")
            record = {
                "provider_ref": ref,
                "idempotency_key": question.idempotency_key,
                "stakeholder_id": question.stakeholder_id,
                "topic": question.topic,
                "question": question.question,
                "work_item_id": question.work_item_id,
                "asked_at": self.clock.now().isoformat(),
                "duplicate": False,
            }
            self.questions[question.idempotency_key] = record
        if fault == FaultMode.LOSE_RESPONSE_AFTER_ACCEPT:
            raise AmbiguousEffectError("stakeholder question response lost", provider_ref=ref)
        return record

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        self._record("lookup", idempotency_key=idempotency_key)
        fault = self._next_fault("lookup")
        if fault in (FaultMode.FAIL_LOOKUP, FaultMode.INDETERMINATE_LOOKUP):
            raise LookupUnavailable("stakeholder lookup unavailable")
        with self._lock:
            return self.questions.get(idempotency_key)

    @property
    def effect_count(self) -> int:
        with self._lock:
            return len(self.questions)


class FakeDeliveryAdapter(_FaultMixin):
    """Fake Factory contract v1 delivery service with stable ``order_id`` semantics."""

    service_name = "delivery"

    def __init__(self, clock: DeterministicClock | None = None, order_prefix: str = "FRG") -> None:
        super().__init__(clock)
        self.order_prefix = order_prefix
        self.orders: dict[str, dict[str, Any]] = {}

    def submit_order(self, request: OrderRequest) -> OrderResult:
        self._record("submit_order", order_id=request.order_id, product_id=request.product_id)
        fault = self._next_fault("submit_order")
        if fault == FaultMode.FAIL_BEFORE_ACCEPT:
            raise AdapterUnavailable("delivery provider unavailable before acceptance")
        with self._lock:
            existing = self.orders.get(request.order_id)
            if existing is not None:
                return OrderResult(
                    order_id=existing["order_id"],
                    status=existing["status"],
                    accepted_at=existing["accepted_at"],
                    reviewer=existing.get("reviewer"),
                    detail=existing.get("detail"),
                    duplicate=True,
                )
            now = self.clock.now()
            record = {
                "order_id": request.order_id,
                "status": "accepted",
                "accepted_at": now,
                "updated_at": now,
                "reviewer": request.acceptance_reviewer,
                "detail": "accepted by synthetic Factory sandbox",
                "request": request.model_dump(mode="json"),
                "history": [{"status": "accepted", "at": now.isoformat()}],
            }
            self.orders[request.order_id] = record
        if fault == FaultMode.LOSE_RESPONSE_AFTER_ACCEPT:
            raise AmbiguousEffectError("delivery response lost after acceptance", provider_ref=request.order_id)
        return OrderResult(
            order_id=request.order_id,
            status="accepted",
            accepted_at=record["accepted_at"],
            reviewer=request.acceptance_reviewer,
            detail=record["detail"],
        )

    def order_status(self, order_id: str) -> OrderStatus | None:
        self._record("order_status", order_id=order_id)
        fault = self._next_fault("order_status")
        if fault == FaultMode.FAIL_LOOKUP:
            raise LookupUnavailable("delivery status lookup unavailable")
        if fault == FaultMode.INDETERMINATE_LOOKUP:
            raise LookupIndeterminate("delivery status lookup indeterminate")
        with self._lock:
            record = self.orders.get(order_id)
        if record is None:
            return None
        return OrderStatus(
            order_id=record["order_id"],
            status=record["status"],
            updated_at=record["updated_at"],
            detail=record.get("detail"),
            reviewer=record.get("reviewer"),
        )

    def set_status(self, order_id: str, status: str, detail: str | None = None) -> None:
        with self._lock:
            record = self.orders[order_id]
            record["status"] = status
            record["updated_at"] = self.clock.now()
            if detail is not None:
                record["detail"] = detail
            record["history"].append({"status": status, "at": record["updated_at"].isoformat()})

    @property
    def effect_count(self) -> int:
        with self._lock:
            return len(self.orders)


class FakeServices:
    """Container of synthetic market service adapters plus the shared fake clock."""

    def __init__(self, clock: DeterministicClock | None = None) -> None:
        self.clock = clock or DeterministicClock()
        self.mail = FakeMailAdapter(self.clock)
        self.calendar = FakeCalendarAdapter(self.clock)
        self.pipeline = FakePipelineAdapter(self.clock)
        self.approvals = FakeApprovalsAdapter(self.clock)
        self.stakeholders = FakeStakeholderAdapter(self.clock)
        self.delivery = FakeDeliveryAdapter(self.clock)

    def effect_counts(self) -> dict[str, int]:
        return {
            "mail": self.mail.effect_count,
            "calendar": self.calendar.effect_count,
            "pipeline": self.pipeline.effect_count,
            "approvals": self.approvals.effect_count,
            "stakeholders": self.stakeholders.effect_count,
            "delivery": self.delivery.effect_count,
        }
