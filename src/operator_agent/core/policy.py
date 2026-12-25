"""Policy tiers, evidence gate and release-time rechecks."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..contracts.common import PolicyTier
from ..contracts.registry import InstructionTemplate, ProductEntry
from .render import (
    ClaimBlocked,
    claim_block,
    payload_hash,
    unapproved_free_text_sentences,
    validate_free_text_claims,
)


@dataclass
class GateInput:
    action_type: str
    proposal_kind: str = ""
    template: InstructionTemplate | None = None
    product: ProductEntry | None = None
    price_credits: int | None = None
    pricing_version: str | None = None
    claim_refs: list[str] = field(default_factory=list)
    extra_claims: list[str] = field(default_factory=list)
    free_text: str = ""
    subject: str = ""
    approved_template_sentences: list[str] = field(default_factory=list)
    contact_id: str | None = None
    suppressed: bool = False
    on_hold: bool = False
    verified_origin_channel: str = "agent_runtime"
    claimed_origin: str | None = None
    signed_terms_valid: bool = True
    owner_discount_approved: bool = False
    injected_message: bool = False


@dataclass
class PolicyOutcome:
    tier: PolicyTier
    decision: str  # allow | wait | deny
    reason: str
    requires_approval: bool = False
    detail: str = ""


def _claims_valid(product: ProductEntry | None, claim_refs: list[str], free_text: str, extra_claims: list[str], subject: str = "") -> str | None:
    if extra_claims:
        return "free_form_product_claims_blocked"
    try:
        validate_free_text_claims(free_text)
        if subject:
            validate_free_text_claims(subject)
    except ClaimBlocked as exc:
        return exc.reason
    try:
        claim_block(product, claim_refs)
    except ClaimBlocked as exc:
        return exc.reason
    return None


def _free_text_needs_approval(gate: GateInput, action_type: str) -> list[str]:
    template = None if action_type == "book_call" else gate.template
    extra = list(gate.approved_template_sentences)
    bad = unapproved_free_text_sentences(gate.free_text, gate.product, template, extra)
    if gate.subject:
        for sentence in unapproved_free_text_sentences(gate.subject, gate.product, template, extra):
            if sentence not in bad:
                bad.append(sentence)
    return bad


def evaluate_gate(gate: GateInput) -> PolicyOutcome:
    """Determine the policy tier and decision for an action before it exists."""
    action = gate.action_type
    if gate.suppressed:
        return PolicyOutcome(PolicyTier.NEVER, "deny", "contact_opted_out")
    if gate.on_hold:
        return PolicyOutcome(PolicyTier.NEVER, "deny", "contact_on_hold")
    if gate.verified_origin_channel not in {"agent_runtime", "scheduler", "owner_channel", "operator_api"}:
        return PolicyOutcome(PolicyTier.NEVER, "deny", "unverified_origin")

    if action in {"first_contact", "follow_up", "reply"}:
        if gate.template is None:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "unknown_template")
        problem = _claims_valid(
            gate.product, gate.claim_refs, gate.free_text, gate.extra_claims, gate.subject
        )
        if problem:
            return PolicyOutcome(PolicyTier.NEVER, "deny", problem)
        if gate.template.status != "approved" or gate.template.requires_approval:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "new_template_requires_owner_approval",
                requires_approval=True,
            )
        if gate.injected_message:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "injected_message_requires_owner_approval",
                requires_approval=True,
            )
        unapproved = _free_text_needs_approval(gate, action)
        if unapproved:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "free_text_requires_owner_approval",
                requires_approval=True,
                detail="Unapproved free-text sentence(s): " + " | ".join(unapproved)[:400],
            )
        return PolicyOutcome(PolicyTier.ACT, "allow", "approved_template_evidence_backed")

    if action == "quote":
        if gate.product is None or gate.product.status != "active":
            return PolicyOutcome(PolicyTier.NEVER, "deny", "unknown_product")
        problem = _claims_valid(
            gate.product, gate.claim_refs, gate.free_text, gate.extra_claims, gate.subject
        )
        if problem:
            return PolicyOutcome(PolicyTier.NEVER, "deny", problem)
        list_price = gate.product.pricing.list_price_credits
        current_revision = gate.product.pricing.price_revision_id
        if gate.price_credits is None:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "missing_price")
        if gate.price_credits < list_price or (gate.pricing_version or "") != current_revision:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "unapproved_price_or_discount")
        if gate.price_credits > list_price:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "price_mismatch")
        if gate.template is None:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "unknown_template")
        if gate.template.status != "approved":
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "new_template_requires_owner_approval",
                requires_approval=True,
            )
        if gate.injected_message:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "injected_message_requires_owner_approval",
                requires_approval=True,
            )
        return PolicyOutcome(
            PolicyTier.WAIT_FOR_APPROVAL,
            "wait",
            "quote_requires_owner_approval",
            requires_approval=True,
        )

    if action == "book_call":
        if gate.injected_message:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "injected_message_requires_owner_approval",
                requires_approval=True,
            )
        unapproved = _free_text_needs_approval(gate, action)
        if unapproved:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "free_text_requires_owner_approval",
                requires_approval=True,
                detail="Unapproved free-text sentence(s): " + " | ".join(unapproved)[:400],
            )
        return PolicyOutcome(PolicyTier.ACT_AND_TELL, "allow", "booking_within_approved_cadence")

    if action == "pilot_order":
        if not gate.signed_terms_valid:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "invalid_or_missing_signed_terms")
        if gate.product is None or gate.product.status != "active":
            return PolicyOutcome(PolicyTier.NEVER, "deny", "unknown_product")
        if gate.injected_message:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "injected_message_requires_owner_approval",
                requires_approval=True,
            )
        return PolicyOutcome(
            PolicyTier.WAIT_FOR_APPROVAL,
            "wait",
            "pilot_order_requires_owner_approval",
            requires_approval=True,
        )

    if action == "status_update":
        if gate.template is None:
            return PolicyOutcome(PolicyTier.NEVER, "deny", "unknown_template")
        problem = _claims_valid(
            gate.product, gate.claim_refs, gate.free_text, gate.extra_claims, gate.subject
        )
        if problem:
            return PolicyOutcome(PolicyTier.NEVER, "deny", problem)
        if gate.template.status != "approved":
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "new_template_requires_owner_approval",
                requires_approval=True,
            )
        if gate.injected_message:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "injected_message_requires_owner_approval",
                requires_approval=True,
            )
        unapproved = _free_text_needs_approval(gate, action)
        if unapproved:
            return PolicyOutcome(
                PolicyTier.WAIT_FOR_APPROVAL,
                "wait",
                "free_text_requires_owner_approval",
                requires_approval=True,
                detail="Unapproved free-text sentence(s): " + " | ".join(unapproved)[:400],
            )
        return PolicyOutcome(PolicyTier.ACT_AND_TELL, "allow", "receipt_backed_status_update")

    if action == "owner_notice":
        return PolicyOutcome(PolicyTier.ACT, "allow", "internal_owner_notice")

    if action == "stakeholder_question":
        return PolicyOutcome(PolicyTier.ACT, "allow", "registered_stakeholder_question")

    if action == "pipeline_update":
        return PolicyOutcome(PolicyTier.ACT, "allow", "internal_pipeline_update")

    return PolicyOutcome(PolicyTier.NEVER, "deny", "unknown_action")


@dataclass
class ReleaseInput:
    action_type: str
    status: str
    payload: dict[str, Any]
    payload_hash: str | None
    payload_revision: int
    policy_tier: str | None
    registry_version: str | None
    price_credits: int | None
    product_id: str | None
    recipient_id: str | None
    contact_id: str | None
    approval: dict[str, Any] | None
    current_product: ProductEntry | None
    template: InstructionTemplate | None
    suppressed: bool
    on_hold: bool
    stopped: bool
    claimed_origin: str | None
    verified_origin: dict[str, Any]
    now: datetime
    action_id: str = ""
    template_version: str | None = None
    template_kind: str | None = None
    follow_ups_in_window: int = 0
    max_follow_ups_per_week: int = 2
    follow_up_window_days: int = 7


@dataclass
class ReleaseOutcome:
    allowed: bool
    reason: str
    detail: str = ""


def _origin_channel(verified_origin: dict[str, Any]) -> str:
    value = verified_origin.get("channel")
    if hasattr(value, "value"):
        value = value.value
    return str(value or "")


def recheck_release(inp: ReleaseInput) -> ReleaseOutcome:
    """Recheck everything that can change between approval and dispatch."""
    if inp.stopped:
        return ReleaseOutcome(False, "stopped", "control switch is stopped")

    verified_channel = _origin_channel(inp.verified_origin)
    if inp.claimed_origin == "manual" and verified_channel != "owner_channel":
        return ReleaseOutcome(
            False,
            "provenance_mismatch",
            "claimed manual origin does not match verified adapter identity",
        )
    if verified_channel not in {"agent_runtime", "scheduler", "owner_channel", "operator_api"}:
        return ReleaseOutcome(False, "unverified_origin", "missing verified origin metadata")

    if inp.suppressed:
        return ReleaseOutcome(False, "contact_opted_out", "contact suppression is active")
    if inp.on_hold:
        return ReleaseOutcome(False, "contact_on_hold", "contact hold is active")

    # A follow-up must also respect the rolling weekly per-contact limit at
    # release time, covering approvals or retries that arrive late.
    if (
        inp.action_type == "follow_up"
        and int(inp.max_follow_ups_per_week) > 0
        and int(inp.follow_ups_in_window) >= int(inp.max_follow_ups_per_week)
    ):
        return ReleaseOutcome(
            False,
            "weekly_follow_up_limit",
            (
                f"{inp.follow_ups_in_window} follow-up(s) already sent to this contact in the "
                f"last {inp.follow_up_window_days} days (limit {inp.max_follow_ups_per_week})"
            ),
        )

    # Stored payload must still hash to the bound payload hash.
    try:
        recomputed_hash = payload_hash(inp.payload)
    except Exception:  # noqa: BLE001
        recomputed_hash = None
    if inp.payload_hash is None or recomputed_hash != inp.payload_hash:
        return ReleaseOutcome(False, "payload_hash_mismatch", "stored payload does not match bound payload hash")

    # Price-bound actions must match the current active terms.
    if inp.action_type in {"quote", "pilot_order"}:
        product = inp.current_product
        if product is None or product.status != "active":
            return ReleaseOutcome(False, "unknown_product", "product is not active")
        if inp.registry_version != product.pricing.price_revision_id:
            return ReleaseOutcome(
                False,
                "stale_price_version",
                f"action binds {inp.registry_version} but active price revision is {product.pricing.price_revision_id}",
            )
        if inp.price_credits != product.pricing.list_price_credits:
            return ReleaseOutcome(
                False,
                "stale_price_version",
                f"action price {inp.price_credits} differs from active list price {product.pricing.list_price_credits}",
            )
        if inp.payload.get("price_credits") not in (None, product.pricing.list_price_credits):
            return ReleaseOutcome(False, "stale_price_version", "rendered payload price differs from active list price")
        if inp.action_type == "quote" and inp.payload.get("price_revision_id") not in (None, inp.registry_version):
            return ReleaseOutcome(False, "stale_price_version", "rendered payload revision differs")

    # Template and claims must still be valid against current registries.
    if inp.action_type in {"first_contact", "follow_up", "reply", "quote", "status_update"}:
        if inp.template is None or inp.template.status != "approved":
            return ReleaseOutcome(False, "template_not_approved", "message template is not approved")
        bound_version = inp.template_version if inp.template_version is not None else inp.payload.get("template_version")
        if bound_version != inp.template.version:
            return ReleaseOutcome(
                False,
                "template_version_mismatch",
                f"action binds template version {bound_version!r} but active version is {inp.template.version!r}",
            )
        expected_kind = {
            "first_contact": {"first_contact", "reply"},
            "follow_up": {"follow_up", "reply"},
            "reply": {"reply"},
            "quote": {"quote"},
            "status_update": {"status_update"},
        }[inp.action_type]
        bound_kind = inp.template_kind if inp.template_kind is not None else inp.payload.get("template_kind")
        if bound_kind is not None and bound_kind != inp.template.kind:
            return ReleaseOutcome(
                False,
                "template_kind_mismatch",
                f"action binds template kind {bound_kind!r} but active kind is {inp.template.kind!r}",
            )
        if inp.template.kind not in expected_kind:
            return ReleaseOutcome(
                False,
                "template_kind_mismatch",
                f"template kind {inp.template.kind!r} is not valid for {inp.action_type}",
            )
        claim_refs = list(inp.payload.get("claim_ids") or [])
        try:
            validate_free_text_claims(inp.payload.get("body", ""))
            validate_free_text_claims(inp.payload.get("subject", ""))
            claim_block(inp.current_product, claim_refs)
        except ClaimBlocked as exc:
            return ReleaseOutcome(False, exc.reason, exc.detail)

    # Approval binding checks.
    if inp.policy_tier == PolicyTier.WAIT_FOR_APPROVAL.value or inp.approval is not None:
        approval = inp.approval
        if approval is None:
            return ReleaseOutcome(False, "approval_missing", "action requires owner approval")
        if approval.get("status") != "approved":
            return ReleaseOutcome(False, f"approval_{approval.get('status', 'invalid')}", "approval is not approved")
        if approval.get("payload_hash") != inp.payload_hash:
            return ReleaseOutcome(False, "approval_payload_mismatch", "approval is bound to a different payload")
        if int(approval.get("revision", 0)) != int(inp.payload_revision):
            return ReleaseOutcome(False, "approval_revision_mismatch", "approval is bound to a different revision")
        recipient = inp.recipient_id or inp.contact_id
        if approval.get("recipient") not in (None, recipient):
            return ReleaseOutcome(False, "approval_recipient_mismatch", "recipient changed after approval")
        if approval.get("registry_version") != inp.registry_version:
            return ReleaseOutcome(False, "approval_version_mismatch", "approval binds a different registry version")
        if approval.get("price_credits") is not None and inp.price_credits is not None:
            if approval.get("price_credits") != inp.price_credits:
                return ReleaseOutcome(False, "approval_price_mismatch", "approval binds a different price")
        expires_at = approval.get("expires_at")
        if expires_at:
            exp = expires_at if isinstance(expires_at, datetime) else datetime.fromisoformat(str(expires_at))
            if exp <= inp.now:
                return ReleaseOutcome(False, "approval_expired", "approval has expired")

    return ReleaseOutcome(True, "release_allowed")
