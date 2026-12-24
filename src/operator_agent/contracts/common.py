"""Shared contract primitives: enums, base model and version constants."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class ContractModel(BaseModel):
    """Base for every persisted and wire contract.

    Extra fields are always forbidden: an unknown field is an invalid contract,
    never silently ignored.
    """

    model_config = ConfigDict(extra="forbid", use_enum_values=False)


class PolicyTier(str, Enum):
    ACT = "act"
    ACT_AND_TELL = "act_and_tell"
    WAIT_FOR_APPROVAL = "wait_for_approval"
    NEVER = "never"


class OriginChannel(str, Enum):
    OWNER_CHANNEL = "owner_channel"
    STAKEHOLDER_CHANNEL = "stakeholder_channel"
    MARKET_ADAPTER = "market_adapter"
    SCHEDULER = "scheduler"
    AGENT_RUNTIME = "agent_runtime"
    OPERATOR_API = "operator_api"


class InboundEventType(str, Enum):
    NEW_PROSPECT = "new_prospect"
    REPLY = "reply"
    OPT_OUT = "opt_out"
    AMBIGUOUS_OPT_OUT = "ambiguous_opt_out"
    BOUNCE = "bounce"
    CALENDAR_CONFIRMATION = "calendar_confirmation"
    PILOT_STATUS_CHANGED = "pilot_status_changed"
    MARKET_SIGNAL = "market_signal"


class ProposalKind(str, Enum):
    LEAD_PLAN = "lead_plan"
    RESEARCH_FINDING = "research_finding"
    OWNER_DISCOVERY_QUESTION = "owner_discovery_question"
    MESSAGE = "message"
    QUOTE = "quote"
    BOOKING = "booking"
    PILOT_TERMS = "pilot_terms"
    PILOT_ORDER = "pilot_order"
    STATUS_UPDATE = "status_update"
    HANDOFF = "handoff"
    OWNER_REPORT = "owner_report"


class ActionType(str, Enum):
    FIRST_CONTACT = "first_contact"
    FOLLOW_UP = "follow_up"
    REPLY = "reply"
    QUOTE = "quote"
    BOOK_CALL = "book_call"
    PILOT_ORDER = "pilot_order"
    STATUS_UPDATE = "status_update"
    OWNER_NOTICE = "owner_notice"
    STAKEHOLDER_QUESTION = "stakeholder_question"
    PIPELINE_UPDATE = "pipeline_update"


class ActionStatus(str, Enum):
    PENDING_APPROVAL = "pending_approval"
    ELIGIBLE = "eligible"
    HELD = "held"
    ATTEMPTED = "attempted"
    SENT = "sent"
    RECONCILED = "reconciled"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    STALE = "stale"
    EXPIRED = "expired"
    AMBIGUOUS = "ambiguous"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    STALE = "stale"
    SUPERSEDED = "superseded"


class AttemptStatus(str, Enum):
    STARTED = "started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"
    RECONCILED = "reconciled"
    FENCED = "fenced"


class ReceiptStatus(str, Enum):
    COMMITTED = "committed"
    RECONCILED = "reconciled"


class ProposalStatus(str, Enum):
    PENDING = "pending"
    RETAINED = "retained"
    COMMITTED = "committed"
    REJECTED = "rejected"
    HELD = "held"
    FENCED = "fenced"


class LeaseStatus(str, Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    RELEASED = "released"


class WorkStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    DEFERRED = "deferred"
    DEAD_LETTER = "dead_letter"


class OwnerCommandType(str, Enum):
    APPROVE_ACTION = "approve_action"
    REJECT_APPROVAL = "reject_approval"
    REJECT_DRAFT = "reject_draft"
    EDIT_DRAFT = "edit_draft"
    UPDATE_PRICE = "update_price"
    UPDATE_RULE = "update_rule"
    APPROVE_TEMPLATE = "approve_template"
    SET_GOAL = "set_goal"
    STOP = "stop"
    RESUME = "resume"
    FORGET_SUBJECT = "forget_subject"
    REPLACE_FACT = "replace_fact"
    STAKEHOLDER_ANSWER = "stakeholder_answer"
    ACTIVATE_CANDIDATE = "activate_candidate"
    REDRIVE_DEAD_LETTER = "redrive_dead_letter"
    ADJUST_PLAN = "adjust_plan"


class TraceKind(str, Enum):
    INGRESS = "ingress"
    ROUTING = "routing"
    DELEGATION = "delegation"
    CONTEXT_ASSEMBLED = "context_assembled"
    MODEL_CALL = "model_call"
    PROPOSAL = "proposal"
    POLICY_DECISION = "policy_decision"
    DISPATCH_GATE = "dispatch_gate"
    DISPATCH = "dispatch"
    RECEIPT = "receipt"
    RECONCILIATION = "reconciliation"
    HEARTBEAT = "heartbeat"
    CONTROL = "control"
    REGISTRY_CHANGE = "registry_change"
    MEMORY = "memory"
    CHECKPOINT = "checkpoint"
    SPEND = "spend"
    DEAD_LETTER = "dead_letter"
    AUTH = "auth"
    ERROR = "error"
    GOAL = "goal"
    AGENT_RUN = "agent_run"
    TOOL_CALL = "tool_call"


class FaultMode(str, Enum):
    SUCCEED = "succeed"
    FAIL_BEFORE_ACCEPT = "fail_before_accept"
    LOSE_RESPONSE_AFTER_ACCEPT = "lose_response_after_accept"
    FAIL_LOOKUP = "fail_lookup"
    INDETERMINATE_LOOKUP = "indeterminate_lookup"


class SchemaVersioned(ContractModel):
    schema_version: Literal["1"] = SCHEMA_VERSION


class VersionedDate(ContractModel):
    """Datetimes in contracts are timezone-aware UTC."""

    @classmethod
    def model_validate(cls, obj, *args, **kwargs):  # type: ignore[override]
        return super().model_validate(obj, *args, **kwargs)
