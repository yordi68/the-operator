"""Versioned registry entry schemas: owner, product, agent and instructions."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .common import ContractModel, PolicyTier, ProposalKind

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def _check_semver(value: str) -> str:
    if not SEMVER.match(value):
        raise ValueError(f"version must be semantic x.y.z, got {value!r}")
    return value


FOLLOW_UP_RULE_ID = "R11"
FOLLOW_UP_RULE_PARAM_DEFAULTS: dict[str, int] = {
    "max_follow_ups": 3,
    "max_follow_ups_per_week": 2,
    "window_days": 7,
    "span_days": 14,
}


class OwnerRule(ContractModel):
    rule_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    scope: str = "business"
    owner_id: str = "ada_quinn"
    source: str = "owner_registry"
    created_at: str | None = None
    # Optional machine-readable rule parameters (for example follow-up caps on
    # R11). They live on the owner rule entry, never on product/agent entries.
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_follow_up_params(self) -> "OwnerRule":
        if self.rule_id != FOLLOW_UP_RULE_ID:
            return self
        for key in FOLLOW_UP_RULE_PARAM_DEFAULTS:
            if key not in self.params or self.params[key] is None:
                continue
            value = self.params[key]
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(
                    f"rule {FOLLOW_UP_RULE_ID} param {key!r} must be a positive integer, got {value!r}"
                )
        return self


class OwnerGoal(ContractModel):
    goal_id: str
    metric: str
    target: float = Field(gt=0)
    window_days: int = Field(default=28, gt=0)
    counting_rule: str


class StakeholderEntry(ContractModel):
    stakeholder_id: str
    name: str
    scopes: list[str] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)


class SpendLimits(ContractModel):
    total_usd: float = Field(gt=0)
    daily_usd: float = Field(gt=0)
    per_agent_daily_usd: float = Field(gt=0)


class OwnerEntry(ContractModel):
    owner_id: str
    version: str
    status: Literal["active", "draft", "retired"] = "active"
    display_name: str
    role: str = "Owner"
    contact: str = ""
    message_voice: str = ""
    goals: list[OwnerGoal] = Field(default_factory=list)
    rules: list[OwnerRule] = Field(default_factory=list)
    stakeholders: list[StakeholderEntry] = Field(default_factory=list)
    spend_limits: SpendLimits
    discount_policy: str = "list price only; no discounts unless the owner approves one in writing"

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        return _check_semver(value)

    @field_validator("rules")
    @classmethod
    def _unique_rules(cls, rules: list[OwnerRule]) -> list[OwnerRule]:
        ids = [r.rule_id for r in rules]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate rule_id in owner rules")
        return rules

    def rule_by_id(self, rule_id: str) -> OwnerRule | None:
        return next((r for r in self.rules if r.rule_id == rule_id), None)


class PriceTerms(ContractModel):
    price_revision_id: str
    list_price_credits: int = Field(gt=0)
    currency: str = "simulated_credits"
    discount_policy: str = "list price only; no discounts"
    effective_at: str | None = None


class EvidenceClaim(ContractModel):
    claim_id: str
    wording: str = Field(min_length=1)
    evidence_file: str = Field(min_length=1)
    pinned_commit: str = "local-fixture"
    scope: str = "pilot"
    verified: bool = False


class DeliveryChannel(ContractModel):
    adapter: str
    config: dict[str, Any] = Field(default_factory=dict)


class ProductEntry(ContractModel):
    product_id: str
    version: str
    status: Literal["active", "draft", "paused", "retired"] = "active"
    owner_id: str
    # The product used when an action does not name one. At most one entry may
    # set it; it replaces hardcoded product fallbacks in the service.
    is_default: bool = False
    name: str
    delivers: str
    for_whom: str
    fit_signals: list[str] = Field(default_factory=list)
    non_fit_signals: list[str] = Field(default_factory=list)
    pricing: PriceTerms
    pilot_terms: dict[str, Any] = Field(default_factory=dict)
    claims: list[EvidenceClaim] = Field(default_factory=list)
    limits: list[str] = Field(default_factory=list)
    delivery_channel: DeliveryChannel
    capacity: dict[str, Any] = Field(default_factory=dict)
    objections: list[dict[str, str]] = Field(default_factory=list)
    lineage: str = ""

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        return _check_semver(value)

    @field_validator("claims")
    @classmethod
    def _unique_claims(cls, claims: list[EvidenceClaim]) -> list[EvidenceClaim]:
        ids = [c.claim_id for c in claims]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate claim_id in product claims")
        return claims

    def claim(self, claim_id: str) -> EvidenceClaim | None:
        return next((c for c in self.claims if c.claim_id == claim_id), None)


class ContextRecipe(ContractModel):
    sources: list[str] = Field(default_factory=list)
    excluded: list[str] = Field(default_factory=list)
    budget_tokens: int = Field(gt=0)
    max_recent_messages: int = 8
    variants: dict[str, int] = Field(default_factory=dict)

    def budget_for(self, variant: str | None = None) -> int:
        if variant and variant in self.variants:
            return self.variants[variant]
        return self.budget_tokens


class ModelBudget(ContractModel):
    model: str = "scripted-operator-v1"
    max_output_tokens: int = Field(default=600, gt=0)
    max_turns: int = Field(default=3, gt=0)
    daily_cost_limit_usd: float = Field(default=0.25, gt=0)


class AgentTool(ContractModel):
    name: str
    description: str = ""
    tier: PolicyTier = PolicyTier.ACT


class AgentRoute(ContractModel):
    """A work purpose this agent can be selected to handle."""

    purpose: str = Field(min_length=1, max_length=120)
    task_kind: str = Field(min_length=1, max_length=120)
    variant: str | None = None
    via_lead: bool = False


class AgentEntry(ContractModel):
    agent_id: str
    version: str
    status: Literal["active", "draft", "retired"] = "active"
    base: str | None = None
    role: str
    goal: str
    instructions: str = Field(min_length=1)
    model: ModelBudget = Field(default_factory=ModelBudget)
    tools: list[AgentTool] = Field(default_factory=list)
    context_recipe: ContextRecipe
    memory_scopes: dict[str, list[str]] = Field(
        default_factory=lambda: {"reads": [], "writes": []}
    )
    triggers: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    evals: list[str] = Field(default_factory=list)
    lineage: str = ""
    # Explicit proposal authority and task-kind authority. When left empty on
    # older custom entries, the executor infers proposal kinds from tools and
    # accepts a delegation task kind as before.
    proposal_kinds: list[str] = Field(default_factory=list)
    task_kinds: list[str] = Field(default_factory=list)
    routes: list[AgentRoute] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        return _check_semver(value)

    @field_validator("proposal_kinds")
    @classmethod
    def _valid_proposal_kinds(cls, values: list[str]) -> list[str]:
        allowed = {kind.value for kind in ProposalKind}
        unknown = [value for value in values if value not in allowed]
        if unknown:
            raise ValueError(f"unknown proposal_kinds: {unknown}")
        if len(values) != len(set(values)):
            raise ValueError("duplicate proposal_kinds")
        return values

    @field_validator("task_kinds")
    @classmethod
    def _valid_task_kinds(cls, values: list[str]) -> list[str]:
        for value in values:
            if not isinstance(value, str) or not value.strip() or len(value) > 120:
                raise ValueError(f"invalid task_kind: {value!r}")
        if len(values) != len(set(values)):
            raise ValueError("duplicate task_kinds")
        return values

    @model_validator(mode="after")
    def _unique_tools(self) -> "AgentEntry":
        names = [t.name for t in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("duplicate tool names")
        purposes = [route.purpose for route in self.routes]
        if len(purposes) != len(set(purposes)):
            raise ValueError("duplicate route purposes")
        return self


class InstructionTemplate(ContractModel):
    template_id: str
    version: str
    status: Literal["approved", "draft", "retired"] = "approved"
    kind: str
    subject_template: str = ""
    body_template: str = Field(min_length=1)
    allowed_free_text: bool = True
    requires_approval: bool = False
    # Fixed neutral sentences an agent may add without a separate owner approval.
    free_text_sentences: list[str] = Field(default_factory=list)
    owner_scope: str = "business"

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        return _check_semver(value)


class RegistryEntryRecord(ContractModel):
    kind: Literal["owner", "product", "agent", "instruction"]
    entry_id: str
    version: str
    status: Literal["active", "superseded", "candidate", "retired"]
    data: dict[str, Any]
    content_hash: str
    created_at: datetime
    activated_at: datetime | None = None
    effective_at: datetime | None = None
    previous_version: str | None = None
    change_reason: str | None = None
