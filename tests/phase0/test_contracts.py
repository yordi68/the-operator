"""Canonical contract validation tests.

Ported from the prototype ``MarketEventInput``/``MarketEvent``/``WorkItem``
and ``ApprovalRevision`` contracts onto ``contracts.InboundEvent``,
``contracts.Proposal`` and ``contracts.Approval``.
"""
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from operator_agent.contracts import (
    ActionType,
    Approval,
    InboundEvent,
    InboundEventType,
    Proposal,
    ProposalKind,
)

START = datetime(2026, 12, 23, 12, tzinfo=UTC)


def test_inbound_event_round_trips_with_verified_source_and_utc_timestamp():
    event = InboundEvent(
        event_id="evt-reply-2",
        source="local_market",
        external_event_id="reply-2",
        type=InboundEventType.REPLY,
        received_at=START,
        prospect_id="synthetic-team",
        contact_id="synthetic-contact",
        text="synthetic reply",
    )

    restored = InboundEvent.model_validate_json(event.model_dump_json())

    assert restored == event
    assert restored.source == "local_market"
    assert restored.type is InboundEventType.REPLY
    assert restored.received_at.utcoffset().total_seconds() == 0


def _valid_inbound():
    return {
        "event_id": "evt-1",
        "source": "local_market",
        "external_event_id": "event-1",
        "type": InboundEventType.REPLY,
        "received_at": START,
        "prospect_id": "synthetic-team",
        "contact_id": "synthetic-contact",
    }


@pytest.mark.parametrize(
    "missing",
    ["event_id", "source", "external_event_id", "type", "received_at"],
)
def test_inbound_event_requires_core_fields(missing):
    payload = _valid_inbound()
    del payload[missing]
    with pytest.raises(ValidationError):
        InboundEvent(**payload)


@pytest.mark.parametrize(
    "changes",
    [
        {"source": ""},
        {"external_event_id": ""},
        {"event_id": ""},
        {"type": "made_up"},
        {"unexpected_field": "not part of the contract"},
    ],
)
def test_inbound_event_rejects_empty_identity_unknown_type_and_extra_fields(changes):
    with pytest.raises(ValidationError):
        InboundEvent(**{**_valid_inbound(), **changes})


def _valid_approval():
    return {
        "approval_id": "approval-1",
        "action_id": "action-1",
        "operation_id": "operation-1",
        "revision": 1,
        "payload_hash": "sha256:synthetic-payload-hash",
        "registry_version": "1.0.0",
        "recipient_id": "synthetic-contact",
        "requested_at": START,
    }


def test_approval_accepts_valid_binding_and_forbids_extra_fields():
    approval = Approval(**_valid_approval())
    assert approval.revision == 1

    with pytest.raises(ValidationError):
        Approval(**{**_valid_approval(), "unexpected_field": "value"})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("revision", 0),
        ("revision", -1),
        ("payload_hash", ""),
        ("registry_version", ""),
    ],
)
def test_approval_rejects_nonpositive_versions_and_empty_binding_fields(field, value):
    with pytest.raises(ValidationError) as error:
        Approval(**{**_valid_approval(), field: value})

    assert any(item["loc"] == (field,) for item in error.value.errors())


def _message_proposal(**overrides):
    return {
        "proposal_id": "prop-1",
        "kind": ProposalKind.MESSAGE,
        "agent_id": "prospect_engagement",
        "template_id": "reply_v1",
        "recipient_id": "synthetic-contact",
        "action_type": ActionType.REPLY,
        "free_text": "Synthetic reply",
        **overrides,
    }


def _quote_proposal(**overrides):
    return {
        "proposal_id": "prop-quote",
        "kind": ProposalKind.QUOTE,
        "agent_id": "prospect_engagement",
        "template_id": "quote_v1",
        "recipient_id": "synthetic-contact",
        "action_type": ActionType.QUOTE,
        "quote_price_credits": 600,
        "product_id": "forge",
        "pricing_version": "V1",
        "free_text": "Synthetic quote",
        **overrides,
    }


def test_proposal_forbids_extra_fields():
    with pytest.raises(ValidationError):
        Proposal(**_message_proposal(call_tool="place_order"))

    with pytest.raises(ValidationError):
        Proposal(**_quote_proposal(extra_claim_text="unregistered claim"))


@pytest.mark.parametrize(
    "payload",
    [
        _message_proposal(template_id=None),
        _message_proposal(recipient_id=None),
        _message_proposal(action_type=None),
        _quote_proposal(pricing_version=None),
        _quote_proposal(quote_price_credits=None),
        _quote_proposal(product_id=None),
        {
            "proposal_id": "prop-book",
            "kind": ProposalKind.BOOKING,
            "agent_id": "prospect_engagement",
            "action_type": ActionType.BOOK_CALL,
            "recipient_id": "synthetic-contact",
            "payload": {},
        },
        {
            "proposal_id": "prop-research",
            "kind": ProposalKind.RESEARCH_FINDING,
            "agent_id": "research",
            "fit": "probably",
        },
        {
            "proposal_id": "prop-order",
            "kind": ProposalKind.PILOT_ORDER,
            "agent_id": "pilot_delivery",
            "payload": {},
        },
    ],
    ids=[
        "message-missing-template",
        "message-missing-recipient",
        "message-missing-action",
        "quote-missing-pricing-version",
        "quote-missing-price",
        "quote-missing-product",
        "booking-missing-slot",
        "research-invalid-fit",
        "pilot-order-missing-order",
    ],
)
def test_proposal_kind_requirements(payload):
    with pytest.raises(ValidationError):
        Proposal(**payload)


def test_valid_proposal_kinds_construct():
    assert Proposal(**_message_proposal()).kind is ProposalKind.MESSAGE
    assert Proposal(**_quote_proposal()).kind is ProposalKind.QUOTE
    booking = Proposal(
        proposal_id="prop-book",
        kind=ProposalKind.BOOKING,
        agent_id="prospect_engagement",
        action_type=ActionType.BOOK_CALL,
        recipient_id="synthetic-contact",
        payload={"slot": "2026-12-24T14:00:00+00:00"},
    )
    assert booking.payload["slot"]
    research = Proposal(
        proposal_id="prop-research",
        kind=ProposalKind.RESEARCH_FINDING,
        agent_id="research",
        fit="fit",
    )
    assert research.fit == "fit"
    order = Proposal(
        proposal_id="prop-order",
        kind=ProposalKind.PILOT_ORDER,
        agent_id="pilot_delivery",
        payload={"order": {"order_id": "FRG-SYNTHETIC-001"}},
    )
    assert order.payload["order"]["order_id"]
