"""Typed work, proposal, approval, dispatch, receipt and trace contracts."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field, model_validator

from .common import (
    ActionStatus,
    ActionType,
    ApprovalStatus,
    AttemptStatus,
    ContractModel,
    LeaseStatus,
    OriginChannel,
    PolicyTier,
    ProposalKind,
    ProposalStatus,
    ReceiptStatus,
    SchemaVersioned,
    TraceKind,
    WorkStatus,
    ensure_utc,
)

from pydantic import field_validator


class VerifiedOrigin(ContractModel):
    """Authority provenance established by code, never by message content."""

    channel: OriginChannel
    actor_id: str = Field(min_length=1)
    verified_by: str = Field(min_length=1)
    scopes: list[str] = Field(default_factory=list)
    claimed_label: str | None = None


class WorkRef(ContractModel):
    work_item_id: str
    prospect_id: str | None = None
    opportunity_id: str | None = None
    inbound_event_id: str | None = None
    cause_key: str
    purpose: str
    status: WorkStatus
    created_at: datetime


class LeaseRef(ContractModel):
    lease_id: str
    prospect_id: str
    run_id: str | None = None
    acquired_at: datetime
    expires_at: datetime
    status: LeaseStatus
    version: int = 1


class DelegationRequest(ContractModel):
    delegation_id: str
    from_agent_id: str
    to_agent_id: str
    causal_work_item_id: str
    prospect_id: str | None = None
    objective: str
    task_kind: str
    input_refs: list[str] = Field(default_factory=list)


class Proposal(ContractModel):
    """Structured output of an agent. Validated by the gate before any effect."""

    proposal_id: str = Field(min_length=1)
    kind: ProposalKind
    agent_id: str
    work_item_id: str | None = None
    prospect_id: str | None = None
    run_id: str | None = None
    lease_id: str | None = None
    inbound_event_id: str | None = None
    reply_purpose: str | None = None
    template_id: str | None = None
    claim_refs: list[str] = Field(default_factory=list)
    free_text: str = ""
    subject: str | None = None
    action_type: ActionType | None = None
    recipient_id: str | None = None
    product_id: str | None = None
    quote_price_credits: int | None = None
    pricing_version: str | None = None
    commitments: list[str] = Field(default_factory=list)
    fit: str | None = None
    handoff_reason: str | None = None
    reason: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    extra_claims: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    claimed_origin: str | None = None

    @model_validator(mode="after")
    def _kind_requirements(self) -> "Proposal":
        if self.kind in {ProposalKind.MESSAGE, ProposalKind.QUOTE, ProposalKind.STATUS_UPDATE}:
            if not self.template_id or not self.recipient_id or not self.action_type:
                raise ValueError("message-like proposals require template_id, recipient_id and action_type")
        if self.kind == ProposalKind.QUOTE:
            if self.quote_price_credits is None or not self.product_id or not self.pricing_version:
                raise ValueError("quote proposals require quote_price_credits, product_id and pricing_version")
        if self.kind == ProposalKind.BOOKING and not self.payload.get("slot"):
            raise ValueError("booking proposals require a slot in payload")
        if self.kind == ProposalKind.RESEARCH_FINDING and self.fit not in {"fit", "not_fit", "needs_info"}:
            raise ValueError("research findings require fit in fit/not_fit/needs_info")
        if self.kind == ProposalKind.PILOT_ORDER and not self.payload.get("order"):
            raise ValueError("pilot order proposals require payload.order")
        expected_action_types = {
            ProposalKind.MESSAGE: {ActionType.FIRST_CONTACT, ActionType.FOLLOW_UP, ActionType.REPLY},
            ProposalKind.QUOTE: {ActionType.QUOTE},
            ProposalKind.BOOKING: {ActionType.BOOK_CALL},
            ProposalKind.STATUS_UPDATE: {ActionType.STATUS_UPDATE},
            ProposalKind.PILOT_ORDER: {ActionType.PILOT_ORDER},
        }
        allowed_actions = expected_action_types.get(self.kind)
        if allowed_actions is not None and self.action_type is not None and self.action_type not in allowed_actions:
            raise ValueError(f"{self.kind.value} proposals require a matching action_type")
        return self


class ProposalRecord(ContractModel):
    proposal_id: str
    run_id: str | None = None
    lease_id: str | None = None
    work_item_id: str | None = None
    prospect_id: str | None = None
    inbound_event_id: str | None = None
    reply_purpose: str | None = None
    kind: str
    payload: dict[str, Any]
    status: ProposalStatus
    rejected_reason: str | None = None
    created_at: datetime
    decided_at: datetime | None = None
    operation_id: str | None = None
    action_id: str | None = None


class Approval(ContractModel):
    approval_id: str
    action_id: str
    operation_id: str | None = None
    revision: int = Field(default=1, ge=1)
    payload_hash: str = Field(min_length=1)
    recipient_id: str | None = None
    registry_version: str = Field(min_length=1)
    price_credits: int | None = None
    product_id: str | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING
    requested_at: datetime
    requested_by: str = "operator"
    decided_at: datetime | None = None
    decided_by: str | None = None
    expires_at: datetime | None = None
    reason: str | None = None


class DispatchAttempt(ContractModel):
    attempt_id: str
    action_id: str
    operation_id: str | None = None
    adapter: str
    provider_key: str
    order_id: str | None = None
    status: AttemptStatus = AttemptStatus.STARTED
    request_fingerprint: str | None = None
    started_at: datetime
    resolved_at: datetime | None = None
    receipt_id: str | None = None
    error: str | None = None


class Receipt(SchemaVersioned):
    receipt_id: str
    operation_id: str
    attempt_id: str | None = None
    action_id: str | None = None
    adapter: str
    provider_ref: str | None = None
    status: ReceiptStatus = ReceiptStatus.COMMITTED
    received_at: datetime
    source: str = "response"
    payload_hash: str | None = None
    registry_version: str | None = None
    price_credits: int | None = None
    recipient_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class TraceEvent(SchemaVersioned):
    trace_id: str
    ts: datetime
    kind: TraceKind
    work_item_id: str | None = None
    prospect_id: str | None = None
    agent_id: str | None = None
    action_id: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("ts")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class SourcedFact(ContractModel):
    entry_id: str
    scope: str
    scope_id: str
    key: str
    value: str
    source: str
    source_type: str = "record"
    observed_at: str
    supersedes: str | None = None
    superseded_by: str | None = None
    forgotten: bool = False
    tombstone: bool = False
    meta: dict[str, Any] = Field(default_factory=dict)


class ContextSection(ContractModel):
    name: str
    text: str
    source_ids: list[str] = Field(default_factory=list)
    registry_versions: dict[str, str] = Field(default_factory=dict)
    tokens: int = 0
    priority: int = 50
    protected: bool = False


class ContextTrace(ContractModel):
    sections: list[dict[str, Any]] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    registry_versions: dict[str, str] = Field(default_factory=dict)
    excluded_scopes: list[str] = Field(default_factory=list)
    measured_tokens: int = 0
    budget_tokens: int = 0
    compacted: bool = False
    compaction_summary: str | None = None
    dropped_message_ids: list[str] = Field(default_factory=list)
    truncated_fields: list[str] = Field(default_factory=list)


class PolicyDecisionRecord(ContractModel):
    decision_id: str
    action_id: str | None = None
    operation_id: str | None = None
    work_item_id: str | None = None
    prospect_id: str | None = None
    agent_id: str | None = None
    action_type: str
    tier: PolicyTier
    decision: str  # allow | deny | wait
    reason: str
    payload_hash: str | None = None
    registry_versions: dict[str, str] = Field(default_factory=dict)
    origin: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None
    created_at: datetime


class ModelCallRecord(ContractModel):
    call_id: str
    agent_id: str
    model: str
    started_at: datetime
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    reservation_id: str | None = None
    status: str = "ok"
    latency_ms: int = 0


class SpendReservation(ContractModel):
    reservation_id: str
    agent_id: str
    day: str
    amount_usd: float
    reserved_at: datetime
    status: str = "held"
    actual_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    model: str | None = None
    settlement_note: str | None = None


class DeadLetter(ContractModel):
    letter_id: str
    source_table: str
    source_id: str
    cause: str
    payload: dict[str, Any] | None = None
    status: str = "quarantined"
    created_at: datetime
    resolved_at: datetime | None = None
    resolution: str | None = None
    original_cause: str | None = None
