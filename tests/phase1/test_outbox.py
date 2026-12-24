"""Phase 1 outbox, attempt, receipt and reconciliation tests.

Ported from the prototype ``SQLiteOutbox``/``FakeService`` tests onto the
canonical ``OperatorService`` outbox (`outbox_actions`, `attempts`,
`receipts`, `messages`) and fake adapters with programmable error modes.
Every test asserts provider call counts and persisted rows.
"""
import json

import pytest

from operator_agent.adapters.fakes import FakeMailAdapter
from operator_agent.contracts import FaultMode
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import Database


def _queue_action(harness, make_event, seed_prospect, *, event_id="evt-outbox", text="Can you tell me more about the scope?"):
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event("outbox-event", "reply", event_id=event_id, text=text),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    assert harness.service.process_next()["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] == "eligible"
    return queued, action


def _provider_counts(services):
    return services.mail.method_counts()


def test_same_business_cause_with_new_wording_does_not_create_a_second_effect(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seeded = seed_prospect(harness.service)
    first = harness.service.ingest_event(
        make_event("reply-cause", "reply", event_id="evt-cause", text="Can you tell me more about scope?"),
        harness.settings.source_token,
    )
    assert first["status"] == "accepted"
    harness.service.run_until_idle()
    original_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert original_action["status"] in {"sent", "reconciled"}
    assert original_action["receipt_id"]
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    original_payload = json.loads(original_action["payload"])

    harness.model.program(
        "engagement.reply",
        {
            "proposal_kind": "message",
            "action_type": "reply",
            "template_id": "reply_v1",
            "recipient_id": "synthetic-contact",
            "claim_refs": ["forge-c1"],
            "free_text": "A materially different wording for the same business reply.",
            "reason": "replayed draft for the same business cause",
        },
    )
    replay_work = harness.service.enqueue_work(
        purpose="reply",
        cause_key="reply:evt-cause:rewording",
        prospect_id="synthetic-team",
        opportunity_id=seeded["opportunity_id"],
        inbound_event_id="evt-cause",
        payload={
            "prospect_id": "synthetic-team",
            "contact_id": "synthetic-contact",
            "opportunity_id": seeded["opportunity_id"],
            "latest_event": {
                "event_id": "evt-cause",
                "text": "Can you tell me more about scope?",
                "subject": None,
                "metadata": {},
                "type": "reply",
                "received_at": "2026-12-23T12:00:00+00:00",
            },
            "reply_purpose": "reply",
        },
    )
    assert replay_work["created"] is True
    replay = harness.service.process_next()

    assert replay["status"] == "done"
    assert len(harness.model.calls) == 2
    actions = harness.db.fetch_all("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert len(actions) == 1
    assert actions[0]["action_id"] == original_action["action_id"]
    assert json.loads(actions[0]["payload"]) == original_payload
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM attempts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    replay_proposal = harness.db.fetch_one(
        "SELECT * FROM proposals WHERE work_item_id=? ORDER BY rowid DESC LIMIT 1",
        (replay_work["work_item_id"],),
    )
    assert replay_proposal["status"] == "rejected"
    assert replay_proposal["rejected_reason"] == "duplicate_active_operation"


def test_known_failed_attempt_retries_after_restart_but_confirmed_never_resends(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    _, action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault("send", FaultMode.FAIL_BEFORE_ACCEPT, count=1)

    failed = harness.service.dispatch_tick()

    assert failed["errors"] == 1
    assert failed["dispatched"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    assert _provider_counts(harness.services)["send"] == 1
    attempt_rows = harness.db.fetch_all("SELECT * FROM attempts ORDER BY rowid")
    assert [row["status"] for row in attempt_rows] == ["failed"]
    pending = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert pending["status"] == "eligible"
    assert pending["attempt_id"] is None
    assert pending["receipt_id"] is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=ScriptedModel(),
    )
    recovered = restarted.service.dispatch_tick()

    assert recovered["dispatched"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 2
    send_keys = [
        call["idempotency_key"] for call in harness.services.mail.calls if call["method"] == "send"
    ]
    assert len(send_keys) == 2 and send_keys[0] == send_keys[1]
    attempts = harness.db.fetch_all("SELECT * FROM attempts ORDER BY rowid")
    assert [row["status"] for row in attempts] == ["failed", "succeeded"]
    confirmed = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert confirmed["status"] == "sent"
    assert confirmed["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1

    again = restarted.service.dispatch_tick()

    assert again["dispatched"] == 0
    assert _provider_counts(harness.services)["send"] == 2
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM attempts")["c"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1


def test_accepted_timeout_is_reconciled_by_lookup_without_repeating_the_effect(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    _, action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault("send", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1)

    ambiguous = harness.service.dispatch_tick()

    assert ambiguous["ambiguous"] == 1
    assert ambiguous["dispatched"] == 0
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 1
    assert _provider_counts(harness.services).get("lookup", 0) == 0
    attempt = harness.db.fetch_one("SELECT * FROM attempts WHERE action_id=?", (action["action_id"],))
    assert attempt["status"] == "ambiguous"
    held = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert held["status"] == "ambiguous"
    assert held["held_reason"] == "ambiguous_effect"
    assert held["receipt_id"] is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    reconciled = harness.service.dispatch_tick()

    assert reconciled["reconciled"] == 1
    assert reconciled["dispatched"] == 0
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 1
    assert _provider_counts(harness.services)["lookup"] == 1
    final_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert final_action["status"] == "reconciled"
    assert final_action["receipt_id"]
    receipt = harness.db.fetch_one("SELECT * FROM receipts WHERE receipt_id=?", (final_action["receipt_id"],))
    assert receipt["source"] == "lookup"
    assert receipt["provider_ref"] == harness.services.mail.messages[action["operation_id"]]["provider_ref"]
    final_attempt = harness.db.fetch_one("SELECT * FROM attempts WHERE action_id=?", (action["action_id"],))
    assert final_attempt["status"] == "reconciled"
    assert final_attempt["receipt_id"] == final_action["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1


@pytest.mark.parametrize("lookup_fault", [FaultMode.INDETERMINATE_LOOKUP, FaultMode.FAIL_LOOKUP])
def test_unknown_remote_effect_stays_held_until_lookup_recovers(
    make_harness, make_event, seed_prospect, lookup_fault
):
    harness = make_harness()
    _, action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault("send", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1)
    first = harness.service.dispatch_tick()
    assert first["ambiguous"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 1
    harness.services.mail.program_fault("lookup", lookup_fault, count=1)

    held = harness.service.dispatch_tick()

    assert held["reconciliation_indeterminate"] == 1
    assert held["reconciled"] == 0
    assert held["dispatched"] == 0
    action_held = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert action_held["status"] in {"ambiguous", "held"}
    assert action_held["held_reason"]
    assert "indeterminate" in action_held["held_reason"]
    assert action_held["receipt_id"] is None
    assert _provider_counts(harness.services)["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    recovered = harness.service.dispatch_tick()

    assert recovered["reconciled"] == 1
    action_final = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert action_final["status"] == "reconciled"
    assert action_final["receipt_id"]
    receipt = harness.db.fetch_one("SELECT * FROM receipts WHERE receipt_id=?", (action_final["receipt_id"],))
    assert receipt["source"] == "lookup"
    assert _provider_counts(harness.services)["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1


def test_process_death_after_provider_acceptance_is_reconciled_on_restart(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    _, action = _queue_action(harness, make_event, seed_prospect)
    harness.service.faults.add("crash_before_receipt_commit")

    crashed = harness.service.dispatch_tick()

    assert crashed["ambiguous"] == 1
    assert "crash_before_receipt_commit" not in harness.service.faults
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 1
    attempt = harness.db.fetch_one("SELECT * FROM attempts WHERE action_id=?", (action["action_id"],))
    assert attempt["status"] == "started"
    pending = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert pending["status"] == "attempted"
    assert pending["attempt_id"] == attempt["attempt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=ScriptedModel(),
    )
    reconciled = restarted.service.dispatch_tick()

    assert reconciled["reconciled"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert _provider_counts(harness.services)["send"] == 1
    final_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert final_action["status"] == "reconciled"
    receipt = harness.db.fetch_one("SELECT * FROM receipts WHERE receipt_id=?", (final_action["receipt_id"],))
    assert receipt["source"] == "lookup"
    assert receipt["attempt_id"] == attempt["attempt_id"]
    assert harness.db.fetch_one("SELECT status FROM attempts WHERE attempt_id=?", (attempt["attempt_id"],))["status"] == "reconciled"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1


class SimulatedProcessDeath(BaseException):
    pass


class CrashingMailAdapter(FakeMailAdapter):
    def send(self, message):
        super().send(message)
        raise SimulatedProcessDeath("simulated process death after remote acceptance")


def test_adapter_process_death_after_acceptance_reconciles_by_lookup_on_restart(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    _, action = _queue_action(harness, make_event, seed_prospect)
    crashing = CrashingMailAdapter(harness.clock)
    harness.services.mail = crashing

    with pytest.raises(SimulatedProcessDeath):
        harness.service.dispatch_tick()

    assert crashing.effect_count == 1
    assert crashing.method_counts()["send"] == 1
    attempt = harness.db.fetch_one("SELECT * FROM attempts WHERE action_id=?", (action["action_id"],))
    assert attempt["status"] == "started"
    pending = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert pending["status"] == "attempted"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=ScriptedModel(),
    )
    reconciled = restarted.service.dispatch_tick()

    assert reconciled["reconciled"] == 1
    assert crashing.effect_count == 1
    assert crashing.method_counts()["send"] == 1
    assert crashing.method_counts()["lookup"] == 1
    final_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert final_action["status"] == "reconciled"
    receipt = harness.db.fetch_one("SELECT * FROM receipts WHERE receipt_id=?", (final_action["receipt_id"],))
    assert receipt["source"] == "lookup"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
