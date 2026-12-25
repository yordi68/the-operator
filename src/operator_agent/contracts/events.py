"""Inbound market events and authenticated owner commands."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Union

from pydantic import Field, TypeAdapter, field_validator

from .common import (
    ContractModel,
    InboundEventType,
    OwnerCommandType,
    SchemaVersioned,
    ensure_utc,
)


class InboundEvent(SchemaVersioned):
    """A verified inbound market event.

    ``event_id`` is the internal unique delivery id; deduplication uses the
    adapter-verified ``source`` plus ``external_event_id``.
    """

    event_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    external_event_id: str = Field(min_length=1)
    type: InboundEventType
    received_at: datetime
    prospect_id: str | None = None
    contact_id: str | None = None
    thread_id: str | None = None
    subject: str | None = None
    text: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("received_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class OwnerCommandBase(ContractModel):
    command_id: str = Field(min_length=1)
    type: OwnerCommandType
    issued_at: datetime
    note: str | None = None

    @field_validator("issued_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class ApproveActionCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.APPROVE_ACTION] = OwnerCommandType.APPROVE_ACTION
    approval_id: str
    payload_hash: str
    registry_version: str


class RejectApprovalCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.REJECT_APPROVAL] = OwnerCommandType.REJECT_APPROVAL
    approval_id: str
    reason: str = ""


class RejectDraftCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.REJECT_DRAFT] = OwnerCommandType.REJECT_DRAFT
    action_id: str
    reason: str = ""


class EditDraftCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.EDIT_DRAFT] = OwnerCommandType.EDIT_DRAFT
    action_id: str
    new_free_text: str = Field(min_length=1)


class UpdatePriceCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.UPDATE_PRICE] = OwnerCommandType.UPDATE_PRICE
    product_id: str
    price_credits: int = Field(gt=0)
    change_reason: str = ""


class UpdateRuleCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.UPDATE_RULE] = OwnerCommandType.UPDATE_RULE
    rule_id: str
    text: str = Field(min_length=1)
    scope: str = "business"
    rationale: str = ""


class ApproveTemplateCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.APPROVE_TEMPLATE] = OwnerCommandType.APPROVE_TEMPLATE
    template_id: str
    template_kind: str
    subject_template: str = ""
    body_template: str = Field(min_length=1)
    allowed_free_text: bool = True
    requires_approval: bool = False
    free_text_sentences: list[str] = []


class SetGoalCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.SET_GOAL] = OwnerCommandType.SET_GOAL
    metric: str
    target: float
    window_days: int = 28
    counting_rule: str = "confirmed calendar bookings with qualified teams"


class StopCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.STOP] = OwnerCommandType.STOP
    reason: str = ""


class ResumeCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.RESUME] = OwnerCommandType.RESUME
    reason: str = ""


class ForgetSubjectCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.FORGET_SUBJECT] = OwnerCommandType.FORGET_SUBJECT
    scope: Literal["contact", "prospect", "work", "business"]
    scope_id: str
    reason: str = "verified_forget_request"


class ReplaceFactCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.REPLACE_FACT] = OwnerCommandType.REPLACE_FACT
    scope: str
    scope_id: str
    key: str
    value: str
    source_note: str = "owner_verified_replacement"


class StakeholderAnswerCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.STAKEHOLDER_ANSWER] = OwnerCommandType.STAKEHOLDER_ANSWER
    topic: str
    question: str
    answer: str
    scope: str = "business"
    activate_as_rule: bool = False


class ActivateCandidateCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.ACTIVATE_CANDIDATE] = OwnerCommandType.ACTIVATE_CANDIDATE
    candidate_id: str


class RedriveDeadLetterCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.REDRIVE_DEAD_LETTER] = OwnerCommandType.REDRIVE_DEAD_LETTER
    letter_id: str
    repair: dict[str, Any] = Field(default_factory=dict)


class AdjustPlanCommand(OwnerCommandBase):
    type: Literal[OwnerCommandType.ADJUST_PLAN] = OwnerCommandType.ADJUST_PLAN
    plan_ref: str
    adjustment: str
    metric: str = "qualified_calls_booked"
    target: float | None = None


OwnerCommandUnion = Union[
    ApproveActionCommand,
    RejectApprovalCommand,
    RejectDraftCommand,
    EditDraftCommand,
    UpdatePriceCommand,
    UpdateRuleCommand,
    ApproveTemplateCommand,
    SetGoalCommand,
    StopCommand,
    ResumeCommand,
    ForgetSubjectCommand,
    ReplaceFactCommand,
    StakeholderAnswerCommand,
    ActivateCandidateCommand,
    RedriveDeadLetterCommand,
    AdjustPlanCommand,
]

OwnerCommand = Annotated[OwnerCommandUnion, Field(discriminator="type")]

OWNER_COMMAND_ADAPTER: TypeAdapter[Any] = TypeAdapter(OwnerCommand)


def parse_owner_command(data: dict[str, Any]):
    """Parse and validate an owner command payload (raises ValidationError)."""
    return OWNER_COMMAND_ADAPTER.validate_python(data)
