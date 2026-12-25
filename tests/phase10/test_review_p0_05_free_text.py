"""P0-05: unapproved model free text waits for exact-hash owner approval."""
from __future__ import annotations

import json

import pytest

from operator_agent.contracts import parse_owner_command
from operator_agent.core.render import payload_hash
from operator_agent.registries.defaults import PRODUCTS_DEFAULT

FORGE_CLAIM = PRODUCTS_DEFAULT[0]["claims"][0]["wording"]


def _program_reply(harness, free_text: str) -> None:
    harness.model.program(
        "engagement.reply",
        {
            "proposal_kind": "message",
            "action_type": "reply",
            "template_id": "reply_v1",
            "recipient_id": "synthetic-contact",
            "claim_refs": ["forge-c1"],
            "free_text": free_text,
            "reason": "p0-05 fixture reply",
        },
        count=1,
    )


def _approve(service, approval, command_id: str = "p0-05-approve") -> dict:
    command = parse_owner_command(
        {
            "command_id": command_id,
            "type": "approve_action",
            "issued_at": service._now().isoformat(),
            "approval_id": approval["approval_id"],
            "payload_hash": approval["payload_hash"],
            "registry_version": approval["registry_version"],
        }
    )
    return service.submit_owner_command(command, service.settings.owner_token)


@pytest.mark.parametrize(
    "free_text",
    [
        "We can do it for 1 credit.",
        "20 percent off.",
        "The pilot is free.",
        "SOC 2 Type II certified.",
        FORGE_CLAIM + " We can do it for 1 credit.",
    ],
    ids=["one-credit", "percent-off", "free-pilot", "soc2", "claim-plus-price"],
)
def test_unapproved_free_text_waits_for_owner_with_exact_payload_hash_and_exact_text(
    make_harness, make_event, seed_prospect, free_text
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    _program_reply(harness, free_text)

    queued = service.ingest_event(
        make_event(
            "p0-05-reply",
            "reply",
            event_id="evt-p0-05-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] == "pending_approval"
    assert action["receipt_id"] is None
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    approval = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'", (action["action_id"],)
    )
    assert approval is not None
    payload = json.loads(action["payload"])
    assert payload["free_text"] == free_text
    assert free_text in action["rendered_payload"]
    assert approval["payload_hash"] == action["payload_hash"]
    assert approval["payload_hash"] == payload_hash(payload)
    request = harness.db.fetch_one("SELECT * FROM approval_requests WHERE approval_id=?", (approval["approval_id"],))
    assert request is not None
    assert free_text in json.loads(request["payload"])["body"]

    approved = _approve(service, approval)
    assert approved["status"] == "applied"
    service.dispatch_tick()
    assert harness.services.effect_counts()["mail"] == 1
    outbound = harness.db.fetch_one("SELECT * FROM messages WHERE direction='outbound'")
    assert outbound is not None
    assert free_text in outbound["body"]


@pytest.mark.parametrize(
    "free_text",
    [
        FORGE_CLAIM,
        "Thanks for the question.",
        FORGE_CLAIM + " If a short call next week works, reply with a time that suits you.",
    ],
    ids=["verified-claim", "approved-courtesy", "claim-plus-template-text"],
)
def test_verified_claim_and_approved_template_text_still_send_without_approval(
    make_harness, make_event, seed_prospect, free_text
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    _program_reply(harness, free_text)

    queued = service.ingest_event(
        make_event(
            "p0-05-allowed",
            "reply",
            event_id="evt-p0-05-allowed",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM approvals")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 1
