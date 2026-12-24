"""Adapter wire contracts: mail, calendar, pipeline, approvals, discovery, delivery, model."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field

from .common import ContractModel, SchemaVersioned


class MailMessage(ContractModel):
    idempotency_key: str
    contact_id: str
    to_address: str
    subject: str
    body: str
    action_type: str
    operation_id: str
    prospect_id: str | None = None
    action_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SendResult(ContractModel):
    provider_ref: str
    idempotency_key: str
    accepted_at: datetime
    duplicate: bool = False


class CalendarRequest(ContractModel):
    idempotency_key: str
    contact_id: str
    prospect_id: str | None = None
    slot: datetime
    duration_minutes: int = 30
    purpose: str = "qualified call"
    metadata: dict[str, Any] = Field(default_factory=dict)


class BookingResult(ContractModel):
    provider_ref: str
    idempotency_key: str
    slot: datetime
    status: str = "confirmed"
    confirmed_at: datetime


class PipelineUpdate(ContractModel):
    idempotency_key: str
    opportunity_id: str
    stage: str
    outcome: str | None = None
    reason: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class OwnerNotification(ContractModel):
    idempotency_key: str
    kind: str
    title: str
    body: str
    action_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class StakeholderQuestion(ContractModel):
    idempotency_key: str
    stakeholder_id: str
    topic: str
    question: str
    work_item_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class OrderRequest(ContractModel):
    """Factory contract v1 pilot order fields."""

    order_id: str = Field(min_length=1)
    product_id: str
    product_name: str
    prospect_id: str
    company: str
    contact_id: str
    scope: str
    price_credits: int = Field(gt=0)
    currency: str = "simulated_credits"
    terms_version: str
    acceptance_reviewer: str
    fixture_ref: str
    delivery_channel: str
    created_at: datetime
    approval_id: str | None = None
    acceptance_criteria: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class OrderResult(ContractModel):
    order_id: str
    status: str  # accepted | in_review | in_progress | delivered | rejected
    accepted_at: datetime
    reviewer: str | None = None
    detail: str | None = None
    duplicate: bool = False


class OrderStatus(ContractModel):
    order_id: str
    status: str
    updated_at: datetime
    detail: str | None = None
    reviewer: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContractCapability(SchemaVersioned):
    service: str
    endpoint: str
    direction: str
    contract_status: str  # verified_local_fixture | unverified_external | blocked
    auth: str
    idempotency: str
    lookup: str
    ordering: str
    notes: str = ""
