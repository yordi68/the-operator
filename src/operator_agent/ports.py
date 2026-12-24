"""Typed ports for model, clock, persistence and market services."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from .contracts.adapters import (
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
from .contracts.model import ModelResponse, ModelTask


@runtime_checkable
class ClockPort(Protocol):
    def now(self) -> datetime: ...


@runtime_checkable
class ModelPort(Protocol):
    def invoke(self, task: ModelTask) -> ModelResponse: ...


@runtime_checkable
class PersistencePort(Protocol):
    def migrate(self) -> None: ...

    def transaction(self): ...

    def close(self) -> None: ...


@runtime_checkable
class MailPort(Protocol):
    def send(self, message: MailMessage) -> SendResult: ...

    def lookup(self, idempotency_key: str) -> SendResult | None: ...


@runtime_checkable
class CalendarPort(Protocol):
    def book(self, request: CalendarRequest) -> BookingResult: ...

    def lookup(self, idempotency_key: str) -> BookingResult | None: ...


@runtime_checkable
class PipelinePort(Protocol):
    def project(self, update: PipelineUpdate) -> dict[str, Any]: ...


@runtime_checkable
class ApprovalsPort(Protocol):
    def notify(self, notification: OwnerNotification) -> dict[str, Any]: ...

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None: ...


@runtime_checkable
class StakeholderPort(Protocol):
    def ask(self, question: StakeholderQuestion) -> dict[str, Any]: ...

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None: ...


@runtime_checkable
class DeliveryPort(Protocol):
    def submit_order(self, request: OrderRequest) -> OrderResult: ...

    def order_status(self, order_id: str) -> OrderStatus | None: ...


@runtime_checkable
class MarketServicesPort(Protocol):
    clock: ClockPort
    mail: MailPort
    calendar: CalendarPort
    pipeline: PipelinePort
    approvals: ApprovalsPort
    stakeholders: StakeholderPort
    delivery: DeliveryPort


@runtime_checkable
class Persistence(Protocol):
    """Minimal key/value persistence contract used by Phase 0 wiring."""

    def get(self, key: str) -> Any: ...

    def set(self, key: str, value: Any) -> None: ...
