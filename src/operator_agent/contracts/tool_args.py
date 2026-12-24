"""Typed argument schemas for scoped registry tools.

The models are the single source of truth for both the Pydantic validation
performed when a tool runs and the JSON Schema shown to models (prompt and
native ``tools``). Scope checks remain in ``ToolScope``/middleware and never
depend on the schema.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolArgsModel(BaseModel):
    # Extra top-level keys pass through to normal proposal validation/scope
    # checks; the typed fields still constrain the essential arguments.
    model_config = ConfigDict(extra="allow")


class DelegateTaskArgs(ToolArgsModel):
    to_agent_id: str
    task_kind: str
    objective: str = ""
    input_refs: list[str] = Field(default_factory=list)


class OwnerQuestionPayload(ToolArgsModel):
    stakeholder_id: str = "theo_grant"
    topic: str
    question: str


class AskStakeholderQuestionArgs(ToolArgsModel):
    payload: OwnerQuestionPayload


class ResearchFindingArgs(ToolArgsModel):
    fit: Literal["fit", "not_fit", "needs_info"]
    product_id: str = ""
    recipient_id: str = ""
    claim_refs: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)


class MessageArgs(ToolArgsModel):
    action_type: Literal["first_contact", "follow_up", "reply"]
    template_id: str
    recipient_id: str
    claim_refs: list[str] = Field(default_factory=list)
    free_text: str = ""
    subject: str = ""


class QuoteArgs(ToolArgsModel):
    template_id: str
    recipient_id: str
    product_id: str
    quote_price_credits: int
    pricing_version: str
    claim_refs: list[str] = Field(default_factory=list)
    free_text: str = ""
    subject: str = ""


class BookingPayload(ToolArgsModel):
    slot: str


class BookingArgs(ToolArgsModel):
    recipient_id: str
    payload: BookingPayload
    claim_refs: list[str] = Field(default_factory=list)
    free_text: str = ""


class HandoffArgs(ToolArgsModel):
    handoff_reason: str
    free_text: str = ""


class PilotOrderData(ToolArgsModel):
    order_id: str
    product_id: str
    prospect_id: str
    contact_id: str
    scope: str
    price_credits: int
    terms_version: str
    acceptance_reviewer: str
    fixture_ref: str


class PilotOrderPayload(ToolArgsModel):
    order: PilotOrderData


class PilotOrderArgs(ToolArgsModel):
    payload: PilotOrderPayload
    product_id: str = ""
    free_text: str = ""


class StatusUpdatePayload(ToolArgsModel):
    order_id: str
    status: str


class StatusUpdateArgs(ToolArgsModel):
    template_id: str
    recipient_id: str
    payload: StatusUpdatePayload
    claim_refs: list[str] = Field(default_factory=list)
    free_text: str = ""


TOOL_ARGS_MODELS: dict[str, type[BaseModel]] = {
    "delegate_task": DelegateTaskArgs,
    "propose_research_finding": ResearchFindingArgs,
    "ask_stakeholder_question": AskStakeholderQuestionArgs,
    "propose_message": MessageArgs,
    "propose_quote": QuoteArgs,
    "propose_booking": BookingArgs,
    "propose_handoff": HandoffArgs,
    "propose_order": PilotOrderArgs,
    "propose_status_update": StatusUpdateArgs,
}


# Tool identity fixes the proposal kind/action type for proposal tools; these
# fields are injected after typed validation so they need not appear in schemas.
TOOL_DEFAULT_PROPOSAL_FIELDS: dict[str, dict[str, str]] = {
    "propose_research_finding": {"proposal_kind": "research_finding"},
    "ask_stakeholder_question": {"proposal_kind": "owner_discovery_question"},
    "propose_message": {"proposal_kind": "message"},
    "propose_quote": {"proposal_kind": "quote", "action_type": "quote"},
    "propose_booking": {"proposal_kind": "booking", "action_type": "book_call"},
    "propose_handoff": {"proposal_kind": "handoff"},
    "propose_order": {"proposal_kind": "pilot_order", "action_type": "pilot_order"},
    "propose_status_update": {"proposal_kind": "status_update", "action_type": "status_update"},
}


def args_model_for_tool(name: str) -> type[BaseModel] | None:
    return TOOL_ARGS_MODELS.get(name.lower())


def _inline(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            return _inline(defs.get(ref.split("/")[-1], {}), defs)
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in {"title", "description", "default", "additionalProperties"}:
                continue
            out[key] = _inline(value, defs)
        return out
    if isinstance(node, list):
        return [_inline(item, defs) for item in node]
    return node


def compact_model_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    defs = schema.get("$defs") if isinstance(schema.get("$defs"), dict) else {}
    result = _inline(schema, defs)
    if not isinstance(result, dict):
        return {"type": "object", "properties": {}}
    result.pop("title", None)
    result.pop("$defs", None)
    return result


def tool_parameters_schema(name: str) -> dict[str, Any] | None:
    model = args_model_for_tool(name)
    if model is None:
        return None
    return compact_model_schema(model)
