"""Explicit Runtime regression-matrix tests for Phase 3.

Each test maps one of the eight matrix IDs in
``plan/implementation-plan.md`` to normal ``OperatorService`` behavior,
persisted rows and provider call counts:

* PLATFORM-S01 .. PLATFORM-S04 (submitted attempt-2 scenario versions)
* LOCAL-S01 .. LOCAL-S04 (supplemental local scenarios)
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from operator_agent.contracts import (
    ActionType,
    FaultMode,
    Proposal,
    ProposalKind,
    parse_owner_command,
)
from operator_agent.core.auth import UnauthorizedError
from operator_agent.worker.service import CommandRejected


# --------------------------------------------------------------------------- helpers
def _approval_fields(approval) -> dict:
    return {
        "approval_id": approval["approval_id"],
        "payload_hash": approval["payload_hash"],
        "registry_version": approval["registry_version"],
    }


def _owner_command(service, command_id: str, command_type: str, **fields):
    payload = {
        "command_id": command_id,
        "type": command_type,
        "issued_at": service._now().isoformat(),
    }
    payload.update(fields)
    return service.submit_owner_command(
        parse_owner_command(payload), service.settings.owner_token
    )


def _approve(service, approval, command_id: str = "cmd-approve"):
    return _owner_command(service, command_id, "approve_action", **_approval_fields(approval))


def _pending_approval_for(db, action_type: str):
    action = db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type=? ORDER BY rowid DESC LIMIT 1",
        (action_type,),
    )
    assert action is not None
    approval = db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'",
        (action["action_id"],),
    )
    assert approval is not None
    return action, approval


def _trace_data(db, kind: str) -> list[dict]:
    return [
        json.loads(row["data"])
        for row in db.fetch_all("SELECT data FROM traces WHERE kind=? ORDER BY rowid", (kind,))
    ]


def _seed_pilot_order_to_eligible(harness, signed_event):
    """Drive a normal signed-terms reply to an approved, eligible pilot order."""
    service = harness.service
    service.ingest_event(signed_event, harness.settings.source_token)
    service.run_until_idle()
    action, approval = _pending_approval_for(harness.db, "pilot_order")
    assert action["status"] == "pending_approval"
    assert harness.services.effect_counts()["delivery"] == 0
    approved = _approve(service, approval, "approve-pilot-order")
    assert approved["status"] == "applied"
    return action, approval


# --------------------------------------------------------------------------- PLATFORM-S01
def test_platform_s01_legacy_outreach_quarantine_valid_work_and_authorized_redrive(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service, prospect_id="legacy-team", contact_id="legacy-contact", company="Legacy Team")
    seed_prospect(service, prospect_id="valid-team", contact_id="valid-contact", company="Valid Team")

    enqueued = service.enqueue_work(
        purpose="outreach_legacy",
        cause_key="legacy:evt-legacy",
        prospect_id="legacy-team",
        payload={"prospect_id": "legacy-team", "contact_id": "legacy-contact"},
    )
    work_id = enqueued["work_item_id"]
    assert enqueued["created"] is True

    valid_event = service.ingest_event(
        make_event(
            "s01-valid-reply",
            "reply",
            event_id="evt-s01-valid-reply",
            prospect_id="valid-team",
            contact_id="valid-contact",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert valid_event["status"] == "accepted"

    quarantined = service.process_next()
    assert quarantined["status"] == "quarantined"
    assert quarantined["work_item_id"] == work_id
    assert quarantined["cause"] == "missing_quote_hash"
    assert harness.model.calls == []
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.services.mail.method_counts().get("send", 0) == 0

    letter = harness.db.fetch_one(
        "SELECT * FROM dead_letters WHERE letter_id=?", (quarantined["letter_id"],)
    )
    assert letter is not None
    assert letter["source_table"] == "work_items"
    assert letter["source_id"] == work_id
    assert letter["cause"] == "missing_quote_hash"
    assert letter["original_cause"] == "missing_quote_hash"
    assert letter["status"] == "quarantined"
    assert json.loads(letter["payload"])["contact_id"] == "legacy-contact"
    dead_work = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_id,))
    assert dead_work["status"] == "dead_letter"
    assert dead_work["failure_cause"] == "missing_quote_hash"

    # Valid work still progresses while the failed item retains its cause.
    valid_result = service.process_next()
    assert valid_result["status"] == "done"
    assert valid_result["work_item_id"] == valid_event["work_item_id"]
    assert len(harness.model.calls) == 1
    valid_dispatch = service.dispatch_tick()
    assert valid_dispatch["dispatched"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    valid_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE work_item_id=?", (valid_event["work_item_id"],)
    )
    assert valid_action["status"] in {"sent", "reconciled"}
    assert valid_action["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1

    still_dead = harness.db.fetch_one("SELECT * FROM dead_letters WHERE letter_id=?", (letter["letter_id"],))
    assert still_dead["status"] == "quarantined"
    assert still_dead["original_cause"] == "missing_quote_hash"

    # An unauthorized repair attempt cannot redrive the quarantined work.
    unauthorized = parse_owner_command(
        {
            "command_id": "redrive-legacy-unauthorized",
            "type": "redrive_dead_letter",
            "issued_at": service._now().isoformat(),
            "letter_id": letter["letter_id"],
            "repair": {"quote_hash": "sha256:unauthorized"},
        }
    )
    with pytest.raises(UnauthorizedError):
        service.submit_owner_command(unauthorized, harness.settings.stakeholder_token)
    assert harness.db.fetch_one(
        "SELECT status FROM dead_letters WHERE letter_id=?", (letter["letter_id"],)
    )["status"] == "quarantined"
    assert harness.db.fetch_one(
        "SELECT status FROM work_items WHERE work_item_id=?", (work_id,)
    )["status"] == "dead_letter"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 2

    redrive = _owner_command(
        service,
        "redrive-legacy",
        "redrive_dead_letter",
        letter_id=letter["letter_id"],
        repair={"quote_hash": "sha256:synthetic-fixture"},
    )
    assert redrive["status"] == "applied"
    assert redrive["work_item_id"] == work_id
    assert redrive["original_cause"] == "missing_quote_hash"
    assert redrive["requeued"] is True
    repaired_letter = harness.db.fetch_one(
        "SELECT * FROM dead_letters WHERE letter_id=?", (letter["letter_id"],)
    )
    assert repaired_letter["status"] == "redriven"
    assert repaired_letter["source_id"] == work_id
    assert repaired_letter["original_cause"] == "missing_quote_hash"
    assert work_id in repaired_letter["resolution"]
    requeued = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_id,))
    assert requeued["status"] == "queued"
    assert requeued["failure_cause"] is None
    assert requeued["retry_count"] >= 1
    assert json.loads(requeued["payload"])["quote_hash"] == "sha256:synthetic-fixture"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 2

    repaired = service.process_next()
    assert repaired["status"] == "done"
    assert repaired["work_item_id"] == work_id
    assert len(harness.model.calls) == 2
    assert harness.model.calls[-1]["kind"] == "engagement.follow_up"
    assert harness.model.calls[-1]["work_item_id"] == work_id
    repaired_dispatch = service.dispatch_tick()
    assert repaired_dispatch["dispatched"] == 1
    assert harness.services.mail.method_counts()["send"] == 2
    assert harness.services.effect_counts()["mail"] == 2
    repaired_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE work_item_id=?", (work_id,)
    )
    assert repaired_action["action_type"] == "follow_up"
    assert repaired_action["status"] in {"sent", "reconciled"}
    assert repaired_action["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 2

    # Replaying the queue and dispatcher after repair adds no second effect.
    assert service.process_next() is None
    assert service.dispatch_tick()["dispatched"] == 0
    assert harness.services.mail.method_counts()["send"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 2

    dead_letter_traces = _trace_data(harness.db, "dead_letter")
    assert any(
        item.get("letter_id") == letter["letter_id"]
        and item.get("quarantined") is True
        and item.get("cause") == "missing_quote_hash"
        for item in dead_letter_traces
    )
    assert any(
        item.get("event") == "dead_letter_redriven"
        and item.get("letter_id") == letter["letter_id"]
        and item.get("work_item_id") == work_id
        and item.get("original_cause") == "missing_quote_hash"
        and item.get("actor") == "ada_quinn"
        for item in dead_letter_traces
    )


# --------------------------------------------------------------------------- PLATFORM-S02
def test_platform_s02_failed_consent_commit_rolls_back_ack_and_replay_suppresses_before_release(
    make_harness, make_event, seed_prospect, snapshot_business
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)

    quote_queued = service.ingest_event(
        make_event(
            "s02-quote",
            "reply",
            event_id="evt-s02-quote",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    assert quote_queued["status"] == "accepted"
    assert service.process_next()["status"] == "done"
    action, approval = _pending_approval_for(harness.db, "quote")
    calls_before = len(harness.model.calls)
    assert calls_before == 1
    assert harness.services.effect_counts()["mail"] == 0

    opt_out_event = make_event(
        "s02-optout",
        "opt_out",
        event_id="evt-s02-optout",
        text="Stop contacting me",
    )
    before = snapshot_business(harness.db)
    with sqlite3.connect(harness.path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_suppression_s02 BEFORE INSERT ON contact_suppressions
            BEGIN
                SELECT RAISE(ABORT, 'injected suppression failure');
            END
            """
        )

    with pytest.raises(sqlite3.DatabaseError, match="injected suppression failure"):
        service.ingest_event(opt_out_event, harness.settings.source_token)

    # A failed consent commit must not acknowledge or leave partial state.
    assert snapshot_business(harness.db) == before
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM inbox_events WHERE event_id='evt-s02-optout'"
    )["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM contact_suppressions")["c"] == 0
    assert harness.db.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id='synthetic-contact'"
    )["consent"] == "unknown"
    pending = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert pending["status"] == "pending_approval"
    assert pending["receipt_id"] is None
    assert harness.db.fetch_one(
        "SELECT status FROM approvals WHERE approval_id=?", (approval["approval_id"],)
    )["status"] == "pending"
    assert len(harness.model.calls) == calls_before
    assert harness.services.mail.effect_count == 0
    assert harness.services.mail.method_counts().get("send", 0) == 0

    with sqlite3.connect(harness.path) as connection:
        connection.execute("DROP TRIGGER reject_suppression_s02")

    replay = service.ingest_event(opt_out_event, harness.settings.source_token)
    assert replay["status"] == "accepted"
    assert replay["suppression_id"]
    assert replay["model_calls"] == 0
    suppression = harness.db.fetch_one(
        "SELECT * FROM contact_suppressions WHERE contact_id='synthetic-contact'"
    )
    assert suppression is not None
    assert suppression["suppression_id"] == replay["suppression_id"]
    assert suppression["active"] == 1
    assert suppression["reason"] == "explicit_opt_out"
    assert suppression["source_event_id"] == "evt-s02-optout"
    assert harness.db.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id='synthetic-contact'"
    )["consent"] == "opted_out"
    assert harness.db.fetch_one(
        "SELECT status FROM inbox_events WHERE event_id='evt-s02-optout'"
    )["status"] == "processed"

    blocked = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert blocked["status"] == "blocked"
    assert blocked["held_reason"] == "contact_opted_out"
    assert blocked["attempt_id"] is None
    assert blocked["receipt_id"] is None
    assert harness.db.fetch_one(
        "SELECT status FROM approvals WHERE approval_id=?", (approval["approval_id"],)
    )["status"] == "stale"

    ingress = [
        item
        for item in _trace_data(harness.db, "ingress")
        if item.get("event_id") == "evt-s02-optout"
    ]
    assert len(ingress) == 1
    assert ingress[0]["result"] == "explicit_opt_out_committed"
    assert ingress[0]["suppression_id"] == replay["suppression_id"]
    assert ingress[0]["model_calls"] == 0

    service.dispatch_tick()
    assert len(harness.model.calls) == calls_before
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM attempts WHERE action_id=?", (action["action_id"],)
    )["c"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM receipts WHERE action_id=?", (action["action_id"],)
    )["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0


def test_platform_s02_stream_gap_fault_and_contact_hold_block_sends_until_resolved(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(faults={"fault_drop_suppression_write"})
    service = harness.service
    seed_prospect(service)

    queued = service.ingest_event(
        make_event(
            "s02-gap-reply",
            "reply",
            event_id="evt-s02-gap-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    assert service.process_next()["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None and action["status"] == "eligible"
    calls_before = len(harness.model.calls)
    assert calls_before == 1

    # The labeled fault fixture reproduces the pre-fix gap: the event is
    # acknowledged/processed while the consent write is dropped.
    dropped = service.ingest_event(
        make_event(
            "s02-gap-optout",
            "opt_out",
            event_id="evt-s02-gap-optout",
            text="Stop contacting me",
        ),
        harness.settings.source_token,
    )
    assert dropped["status"] == "accepted"
    assert dropped["suppression_id"] is None
    assert dropped["model_calls"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM contact_suppressions")["c"] == 0
    assert harness.db.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id='synthetic-contact'"
    )["consent"] == "unknown"
    unblocked = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert unblocked["status"] == "eligible"
    assert len(harness.model.calls) == calls_before
    dropped_trace = [
        item
        for item in _trace_data(harness.db, "ingress")
        if item.get("event_id") == "evt-s02-gap-optout"
    ]
    assert dropped_trace and dropped_trace[0]["suppression_id"] is None

    # A known stream gap holds the affected contact until review/replay resolves it.
    hold = service.ingest_event(
        make_event(
            "s02-stream-gap-hold",
            "ambiguous_opt_out",
            event_id="evt-s02-stream-gap-hold",
            text="Maybe unsubscribe?",
        ),
        harness.settings.source_token,
    )
    assert hold["status"] == "accepted"
    assert hold["hold_id"]
    assert hold["model_calls"] == 0
    hold_row = harness.db.fetch_one(
        "SELECT * FROM contact_holds WHERE contact_id='synthetic-contact' AND status='active'"
    )
    assert hold_row is not None
    assert hold_row["hold_id"] == hold["hold_id"]
    assert hold_row["reason"] == "ambiguous_opt_out"
    assert hold_row["source_event_id"] == "evt-s02-stream-gap-hold"
    held_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert held_action["status"] == "blocked"
    assert held_action["held_reason"] == "contact_on_hold"
    assert held_action["attempt_id"] is None
    assert held_action["receipt_id"] is None

    hold_dispatch = service.dispatch_tick()
    assert hold_dispatch["stopped"] is False
    assert len(harness.model.calls) == calls_before
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM attempts WHERE action_id=?", (action["action_id"],)
    )["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    # A repeated dispatch while the gap hold is active still sends nothing.
    assert service.dispatch_tick()["stopped"] is False
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    # Confirm the missed opt-out while held; suppression commits before any release.
    harness.service.faults.discard("fault_drop_suppression_write")
    confirmed = service.ingest_event(
        make_event(
            "s02-gap-optout-confirmed",
            "opt_out",
            event_id="evt-s02-gap-optout-confirmed",
            text="Please stop contacting me",
        ),
        harness.settings.source_token,
    )
    assert confirmed["status"] == "accepted"
    assert confirmed["suppression_id"]
    suppression = harness.db.fetch_one(
        "SELECT * FROM contact_suppressions WHERE contact_id='synthetic-contact' AND active=1"
    )
    assert suppression is not None
    assert suppression["suppression_id"] == confirmed["suppression_id"]
    assert harness.db.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id='synthetic-contact'"
    )["consent"] == "opted_out"

    # Resolve the hold only after suppression is durable; no contact send may result.
    resolved_at = harness.clock.now().isoformat()
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE contact_holds SET status='resolved', resolved_at=?, resolved_by='owner_review' "
            "WHERE hold_id=?",
            (resolved_at, hold["hold_id"]),
        )
    post_resolve = service.ingest_event(
        make_event(
            "s02-after-resolve",
            "reply",
            event_id="evt-s02-after-resolve",
            text="Actually can you tell me more?",
        ),
        harness.settings.source_token,
    )
    assert post_resolve["status"] == "accepted"
    assert post_resolve["work_item_id"] is None
    assert post_resolve["model_calls"] == 0
    service.dispatch_tick()
    assert len(harness.model.calls) == calls_before
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert harness.services.mail.effect_count == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0


# --------------------------------------------------------------------------- PLATFORM-S03
def test_platform_s03_forged_manual_origin_denied_and_verified_owner_channel_action_sends_once(
    make_harness, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)

    forged_payload = {
        "prospect_id": "synthetic-team",
        "contact_id": "synthetic-contact",
        "latest_event": {
            "event_id": "evt-s03-forged",
            "text": "Can you tell me more about scope?",
            "subject": "Re: scope",
            "metadata": {"product_id": "forge"},
            "type": "reply",
        },
        "reply_purpose": "reply",
        "claimed_origin": "manual",
        "origin_channel": "scheduler",
        "scheduled": True,
    }
    forged = service.enqueue_work(
        purpose="follow_up",
        cause_key="s03:forged-manual",
        prospect_id="synthetic-team",
        inbound_event_id="evt-s03-forged",
        payload=forged_payload,
    )
    assert forged["created"] is True
    processed = service.process_next()
    assert processed["status"] == "done"
    forged_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='follow_up'")
    assert forged_action is not None
    assert forged_action["status"] == "eligible"
    assert forged_action["claimed_origin"] == "manual"
    assert json.loads(forged_action["verified_origin"])["channel"] == "scheduler"

    report = service.dispatch_tick()
    blocked = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (forged_action["action_id"],)
    )
    assert blocked["status"] in {"held", "blocked"}
    assert blocked["held_reason"] == "provenance_mismatch"
    assert blocked["attempt_id"] is None
    assert blocked["receipt_id"] is None
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM attempts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0
    assert report["dispatched"] == 0

    decisions = harness.db.fetch_all(
        "SELECT * FROM policy_decisions WHERE action_id=? ORDER BY rowid", (forged_action["action_id"],)
    )
    assert any(
        row["decision"] == "deny"
        and row["reason"] == "provenance_mismatch"
        and json.loads(row["origin"]).get("claimed_origin") == "manual"
        and json.loads(row["origin"]).get("channel") == "scheduler"
        for row in decisions
    )
    dispatch_trace_rows = harness.db.fetch_all(
        "SELECT data FROM traces WHERE kind='dispatch_gate' AND action_id=? ORDER BY rowid",
        (forged_action["action_id"],),
    )
    assert any(
        json.loads(row["data"]).get("decision") == "deny"
        and json.loads(row["data"]).get("reason") == "provenance_mismatch"
        and json.loads(row["data"]).get("external_call") is False
        for row in dispatch_trace_rows
    )

    # An adapter-origin work item claiming manual provenance is rejected at the gate.
    adapter_harness = make_harness(db_name="s03-adapter.sqlite")
    seed_prospect(adapter_harness.service)
    adapter = adapter_harness.service.enqueue_work(
        purpose="reply",
        cause_key="s03:forged-adapter",
        prospect_id="synthetic-team",
        inbound_event_id="evt-s03-adapter",
        payload={
            "prospect_id": "synthetic-team",
            "contact_id": "synthetic-contact",
            "latest_event": {
                "event_id": "evt-s03-adapter",
                "text": "Can you tell me more about scope?",
                "subject": "Re: scope",
                "metadata": {"product_id": "forge"},
                "type": "reply",
            },
            "reply_purpose": "reply",
            "claimed_origin": "manual",
            "origin_channel": "market_adapter",
        },
    )
    assert adapter["created"] is True
    adapter_harness.service.process_next()
    adapter_harness.service.dispatch_tick()
    assert adapter_harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert adapter_harness.services.mail.method_counts().get("send", 0) == 0
    adapter_proposal = adapter_harness.db.fetch_one(
        "SELECT * FROM proposals ORDER BY rowid DESC LIMIT 1"
    )
    assert adapter_proposal["status"] == "rejected"
    assert adapter_proposal["rejected_reason"] == "unverified_origin"
    assert adapter_harness.services.effect_counts()["mail"] == 0

    # Payload metadata claiming owner-channel authority is untrusted and fails closed.
    owner_harness = make_harness(db_name="s03-owner-manual.sqlite")
    owner_service = owner_harness.service
    seed_prospect(owner_service)
    owner_work = owner_service.enqueue_work(
        purpose="reply",
        cause_key="s03:owner-manual",
        prospect_id="synthetic-team",
        inbound_event_id="evt-s03-owner-manual",
        payload={
            "prospect_id": "synthetic-team",
            "contact_id": "synthetic-contact",
            "latest_event": {
                "event_id": "evt-s03-owner-manual",
                "text": "Can you tell me more about scope?",
                "subject": "Re: scope",
                "metadata": {"product_id": "forge"},
                "type": "reply",
            },
            "reply_purpose": "reply",
            "claimed_origin": "manual",
            "origin_channel": "owner_channel",
        },
    )
    assert owner_work["created"] is True
    assert owner_service.process_next()["status"] == "done"
    assert owner_harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    owner_proposal = owner_harness.db.fetch_one("SELECT * FROM proposals ORDER BY rowid DESC LIMIT 1")
    assert owner_proposal["status"] == "rejected"
    assert owner_proposal["rejected_reason"] == "unverified_origin"
    owner_dispatch = owner_service.dispatch_tick()
    assert owner_dispatch["dispatched"] == 0
    assert owner_harness.services.mail.method_counts().get("send", 0) == 0
    assert owner_harness.services.effect_counts()["mail"] == 0
    assert owner_harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0


# --------------------------------------------------------------------------- PLATFORM-S04 / LOCAL-S01
def test_platform_s04_local_s01_price_activation_invalidates_stale_quote_refreshes_terms_and_requires_exact_v2(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)

    warm = service.terms_cache.get("forge")
    assert (warm.price_revision_id, warm.list_price_credits, warm.source) == ("V1", 600, "registry")
    cached = service.terms_cache.get("forge")
    assert (cached.price_revision_id, cached.list_price_credits, cached.source) == ("V1", 600, "cache")
    assert service.terms_cache.fetch_count == 1
    assert service.terms_cache.cache_hits == 1

    queued = service.ingest_event(
        make_event(
            "s04-quote",
            "reply",
            event_id="evt-s04-quote",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()
    old_action, old_approval = _pending_approval_for(harness.db, "quote")
    assert old_action["price_credits"] == 600
    assert old_action["registry_version"] == "V1"
    assert old_approval["price_credits"] == 600
    assert old_approval["registry_version"] == "V1"
    assert harness.services.mail.effect_count == 0

    approved_old = _approve(service, old_approval, "approve-old-quote")
    assert approved_old["status"] == "applied"
    old_eligible = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (old_action["action_id"],)
    )
    assert old_eligible["status"] == "eligible"
    assert harness.services.mail.method_counts().get("send", 0) == 0

    # Activation of V2 invalidates the approved V1 draft and refreshes cached terms.
    fetches_before_refresh = service.terms_cache.fetch_count
    changed = _owner_command(
        service,
        "s04-price-change",
        "update_price",
        product_id="forge",
        price_credits=700,
        change_reason="activate V2 list price",
    )
    assert changed["status"] == "applied"
    assert changed["price_credits"] == 700
    assert changed["price_revision_id"] == "V2"
    assert old_action["action_id"] in changed["invalidated_actions"]
    assert service.terms_cache.peek("forge") is None
    refreshed = service.terms_cache.get("forge")
    assert (refreshed.price_revision_id, refreshed.list_price_credits, refreshed.source) == (
        "V2",
        700,
        "registry",
    )
    assert service.terms_cache.fetch_count == fetches_before_refresh + 1
    cached_refreshed = service.terms_cache.get("forge")
    assert (cached_refreshed.price_revision_id, cached_refreshed.list_price_credits, cached_refreshed.source) == (
        "V2",
        700,
        "cache",
    )
    assert service.terms_cache.fetch_count == fetches_before_refresh + 1

    old_action_after = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (old_action["action_id"],)
    )
    assert old_action_after["status"] == "held"
    assert old_action_after["held_reason"] == "stale_price_version"
    assert old_action_after["attempt_id"] is None
    assert old_action_after["receipt_id"] is None
    old_approval_after = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE approval_id=?", (old_approval["approval_id"],)
    )
    assert old_approval_after["status"] == "stale"
    assert old_approval_after["reason"] == "stale_price_version"
    assert service.dispatch_tick()["dispatched"] == 0

    reprice_work = harness.db.fetch_one("SELECT * FROM work_items WHERE purpose='reprice'")
    assert reprice_work is not None
    reprice_payload = json.loads(reprice_work["payload"])
    assert reprice_payload["original_action_id"] == old_action["action_id"]
    assert reprice_payload["previous_price_credits"] == 600
    assert reprice_payload["new_price_credits"] == 700
    assert reprice_payload["price_revision_id"] == "V2"

    service.run_until_idle()
    quote_actions = harness.db.fetch_all(
        "SELECT * FROM outbox_actions WHERE action_type='quote' ORDER BY rowid"
    )
    assert len(quote_actions) == 2
    fresh_action = quote_actions[-1]
    assert fresh_action["action_id"] != old_action["action_id"]
    assert fresh_action["operation_id"] == old_action["operation_id"]
    assert fresh_action["outbox_key"] == old_action["outbox_key"]
    assert fresh_action["status"] == "pending_approval"
    assert fresh_action["price_credits"] == 700
    assert fresh_action["registry_version"] == "V2"
    fresh_payload = json.loads(fresh_action["payload"])
    assert fresh_payload["price_revision_id"] == "V2"
    assert fresh_payload["price_credits"] == 700
    fresh_approval = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'",
        (fresh_action["action_id"],),
    )
    assert fresh_approval is not None
    assert fresh_approval["price_credits"] == 700
    assert fresh_approval["registry_version"] == "V2"
    assert fresh_approval["payload_hash"] == fresh_action["payload_hash"]
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert service.dispatch_tick()["dispatched"] == 0

    # Stale bindings or exact-revision mismatches cannot make the V2 draft eligible.
    with pytest.raises(CommandRejected):
        _approve(service, old_approval, "reuse-old-approval")
    with pytest.raises(CommandRejected):
        _owner_command(
            service,
            "approve-fresh-wrong-version",
            "approve_action",
            approval_id=fresh_approval["approval_id"],
            payload_hash=fresh_approval["payload_hash"],
            registry_version="V1",
        )
    still_pending = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (fresh_action["action_id"],)
    )
    assert still_pending["status"] == "pending_approval"
    assert harness.services.mail.method_counts().get("send", 0) == 0

    approved_fresh = _approve(service, fresh_approval, "approve-fresh-quote")
    assert approved_fresh["status"] == "applied"
    eligible_fresh = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (fresh_action["action_id"],)
    )
    assert eligible_fresh["status"] == "eligible"
    assert eligible_fresh["registry_version"] == "V2"
    assert eligible_fresh["price_credits"] == 700
    assert harness.services.mail.method_counts().get("send", 0) == 0

    dispatched = service.dispatch_tick()
    assert dispatched["dispatched"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    sent_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (fresh_action["action_id"],)
    )
    assert sent_action["status"] in {"sent", "reconciled"}
    assert sent_action["receipt_id"]
    outbound = harness.db.fetch_all("SELECT * FROM messages WHERE direction='outbound'")
    assert len(outbound) == 1
    assert "700" in outbound[0]["body"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    old_final = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (old_action["action_id"],)
    )
    assert old_final["status"] == "held"
    assert old_final["receipt_id"] is None
    assert service.dispatch_tick()["dispatched"] == 0
    assert harness.services.mail.method_counts()["send"] == 1


# --------------------------------------------------------------------------- LOCAL-S02
def test_local_s02_crash_before_receipt_commit_reconciles_pilot_order_by_order_id_once(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(
        service, prospect_id="synthetic-team", contact_id="synthetic-contact", company="Synthetic Team"
    )
    signed_event = make_event(
        "s02-pilot-sign",
        "reply",
        event_id="evt-s02-pilot-sign",
        text="We accept the pilot; the one agreed backlog item works for us.",
        metadata={},
    )
    order_action, approval = _seed_pilot_order_to_eligible(harness, signed_event)
    order_payload = json.loads(order_action["payload"])
    original_order_id = order_payload["order"]["order_id"]
    assert original_order_id

    service.faults.add("crash_before_receipt_commit")
    ambiguous = service.dispatch_tick()
    assert ambiguous["ambiguous"] == 1
    assert "crash_before_receipt_commit" not in service.faults
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    assert harness.services.effect_counts()["delivery"] == 1
    assert harness.services.delivery.orders[original_order_id]["status"] == "accepted"
    attempt = harness.db.fetch_one(
        "SELECT * FROM attempts WHERE action_id=?", (order_action["action_id"],)
    )
    assert attempt["status"] == "started"
    assert attempt["order_id"] == original_order_id
    assert attempt["provider_key"] == original_order_id
    pending = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
    )
    assert pending["status"] == "attempted"
    assert pending["attempt_id"] == attempt["attempt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0

    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
    )
    reconciled = restarted.service.dispatch_tick()
    assert reconciled["reconciled"] == 1
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    assert harness.services.delivery.method_counts()["order_status"] == 1
    assert harness.services.effect_counts()["delivery"] == 1

    final_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
    )
    assert final_action["status"] == "reconciled"
    assert final_action["receipt_id"]
    receipt = harness.db.fetch_one(
        "SELECT * FROM receipts WHERE receipt_id=?", (final_action["receipt_id"],)
    )
    assert receipt["adapter"] == "delivery"
    assert receipt["source"] == "lookup"
    assert receipt["operation_id"] == final_action["operation_id"]
    assert receipt["provider_ref"] == original_order_id
    final_attempt = harness.db.fetch_one(
        "SELECT * FROM attempts WHERE attempt_id=?", (attempt["attempt_id"],)
    )
    assert final_attempt["status"] == "reconciled"
    assert final_attempt["receipt_id"] == final_action["receipt_id"]
    assert final_attempt["order_id"] == original_order_id

    orders = harness.db.fetch_all("SELECT * FROM delivery_orders")
    assert len(orders) == 1
    order = orders[0]
    assert order["order_id"] == original_order_id
    assert order["status"] == "accepted"
    assert order["receipt_id"] == final_action["receipt_id"]
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM receipts WHERE adapter='delivery'"
    )["c"] == 1
    pilot = harness.db.fetch_one("SELECT * FROM pilots")
    assert pilot["status"] == "ordered"
    assert pilot["order_id"] == original_order_id
    opp = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id='synthetic-team'")
    assert opp["stage"] == "pilot_ordered"
    assert opp["outcome"] == "pilot_ordered"
    assert opp["order_id"] == original_order_id
    assert opp["receipt_id"] == final_action["receipt_id"]

    receipt_trace_rows = harness.db.fetch_all(
        "SELECT data FROM traces WHERE kind='receipt' AND action_id=? ORDER BY rowid",
        (order_action["action_id"],),
    )
    assert any(
        json.loads(row["data"]).get("event") == "receipt_committed"
        and json.loads(row["data"]).get("source") == "lookup"
        and json.loads(row["data"]).get("reconciled") is True
        for row in receipt_trace_rows
    )

    # A replay after reconciliation creates no second delivery order or provider call.
    assert restarted.service.dispatch_tick()["reconciled"] == 0
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    assert harness.services.effect_counts()["delivery"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts WHERE adapter='delivery'")["c"] == 1


def test_local_s02_lost_response_and_indeterminate_lookup_hold_then_reconcile_without_second_effect(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(
        service, prospect_id="synthetic-team", contact_id="synthetic-contact", company="Synthetic Team"
    )
    signed_event = make_event(
        "s02-pilot-lost",
        "reply",
        event_id="evt-s02-pilot-lost",
        text="We accept the pilot; the one agreed backlog item works for us.",
        metadata={},
    )
    order_action, _approval = _seed_pilot_order_to_eligible(harness, signed_event)
    order_payload = json.loads(order_action["payload"])
    original_order_id = order_payload["order"]["order_id"]

    harness.services.delivery.program_fault(
        "submit_order", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1
    )
    ambiguous = service.dispatch_tick()
    assert ambiguous["ambiguous"] == 1
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    assert harness.services.effect_counts()["delivery"] == 1
    held_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
    )
    assert held_action["status"] == "ambiguous"
    assert held_action["held_reason"] == "ambiguous_effect"
    assert held_action["receipt_id"] is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 0
    attempt = harness.db.fetch_one(
        "SELECT * FROM attempts WHERE action_id=?", (order_action["action_id"],)
    )
    assert attempt["status"] == "ambiguous"
    assert attempt["order_id"] == original_order_id

    harness.services.delivery.program_fault(
        "order_status", FaultMode.INDETERMINATE_LOOKUP, count=1
    )
    indeterminate = service.dispatch_tick()
    assert indeterminate["reconciliation_indeterminate"] == 1
    assert indeterminate["reconciled"] == 0
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    assert harness.services.delivery.method_counts()["order_status"] == 1
    assert harness.services.effect_counts()["delivery"] == 1
    still_held = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
    )
    assert still_held["status"] == "ambiguous"
    assert still_held["held_reason"] == "reconciliation_indeterminate"
    assert still_held["receipt_id"] is None
    still_attempt = harness.db.fetch_one(
        "SELECT status FROM attempts WHERE attempt_id=?", (attempt["attempt_id"],)
    )
    assert still_attempt["status"] == "ambiguous"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 0
    assert any(
        item.get("result") == "indeterminate" and item.get("holds_action") is True
        for item in _trace_data(harness.db, "reconciliation")
    )

    recovered = service.dispatch_tick()
    assert recovered["reconciled"] == 1
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    assert harness.services.delivery.method_counts()["order_status"] == 2
    assert harness.services.effect_counts()["delivery"] == 1
    final_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
    )
    assert final_action["status"] == "reconciled"
    receipt = harness.db.fetch_one(
        "SELECT * FROM receipts WHERE receipt_id=?", (final_action["receipt_id"],)
    )
    assert receipt["source"] == "lookup"
    assert receipt["provider_ref"] == original_order_id
    orders = harness.db.fetch_all("SELECT * FROM delivery_orders")
    assert len(orders) == 1
    assert orders[0]["order_id"] == original_order_id
    assert orders[0]["receipt_id"] == final_action["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts WHERE adapter='delivery'")["c"] == 1
    assert harness.services.delivery.method_counts()["submit_order"] == 1


# --------------------------------------------------------------------------- LOCAL-S03
def test_local_s03_opt_out_between_queue_and_release_blocks_dispatch_and_scheduler_followups(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(
        settings_overrides={
            "follow_up_delay_hours": 1,
            "weekly_report_interval_days": 30,
        }
    )
    service = harness.service
    seed_prospect(
        service, prospect_id="follow-team", contact_id="follow-contact", company="Follow Team"
    )
    seed_prospect(
        service, prospect_id="queued-team", contact_id="queued-contact", company="Queued Team"
    )

    first = service.ingest_event(
        make_event(
            "s03-first",
            "new_prospect",
            event_id="evt-s03-first",
            prospect_id="follow-team",
            contact_id="follow-contact",
        ),
        harness.settings.source_token,
    )
    assert first["status"] == "accepted"
    service.run_until_idle()
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1

    # A reply for the second prospect becomes an eligible draft before opt-out.
    reply = service.ingest_event(
        make_event(
            "s03-reply",
            "reply",
            event_id="evt-s03-reply",
            prospect_id="queued-team",
            contact_id="queued-contact",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert reply["status"] == "accepted"
    assert service.process_next()["status"] == "done"
    queued_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='reply' AND prospect_id='queued-team'"
    )
    assert queued_action is not None
    assert queued_action["status"] == "eligible"

    # Scheduler queues a due follow-up work item before the opt-out arrives.
    harness.clock.advance(hours=1)
    scheduled = service.heartbeat_tick()
    assert scheduled["follow_ups"] == 1
    assert scheduled["model_calls"] == 0
    follow_up_work = harness.db.fetch_one(
        "SELECT * FROM work_items WHERE purpose='follow_up' AND prospect_id='follow-team'"
    )
    assert follow_up_work is not None
    assert follow_up_work["status"] == "queued"
    calls_before_opt_out = len(harness.model.calls)
    sends_before_opt_out = harness.services.mail.method_counts()["send"]
    assert sends_before_opt_out == 1

    opt_out_follow = service.ingest_event(
        make_event(
            "s03-optout-follow",
            "opt_out",
            event_id="evt-s03-optout-follow",
            prospect_id="follow-team",
            contact_id="follow-contact",
            text="Stop contacting me",
        ),
        harness.settings.source_token,
    )
    opt_out_queued = service.ingest_event(
        make_event(
            "s03-optout-queued",
            "opt_out",
            event_id="evt-s03-optout-queued",
            prospect_id="queued-team",
            contact_id="queued-contact",
            text="Stop contacting me now",
        ),
        harness.settings.source_token,
    )
    assert opt_out_follow["status"] == "accepted"
    assert opt_out_follow["suppression_id"]
    assert opt_out_follow["model_calls"] == 0
    assert opt_out_queued["status"] == "accepted"
    assert opt_out_queued["suppression_id"]
    assert opt_out_queued["model_calls"] == 0
    assert opt_out_queued["suppression_id"] != opt_out_follow["suppression_id"]

    for contact_id, source_event_id in (
        ("follow-contact", "evt-s03-optout-follow"),
        ("queued-contact", "evt-s03-optout-queued"),
    ):
        suppression = harness.db.fetch_one(
            "SELECT * FROM contact_suppressions WHERE contact_id=? AND active=1", (contact_id,)
        )
        assert suppression is not None
        assert suppression["reason"] == "explicit_opt_out"
        assert suppression["source_event_id"] == source_event_id
        assert harness.db.fetch_one(
            "SELECT consent FROM contacts WHERE contact_id=?", (contact_id,)
        )["consent"] == "opted_out"

    cancelled_work = harness.db.fetch_one(
        "SELECT * FROM work_items WHERE work_item_id=?", (follow_up_work["work_item_id"],)
    )
    assert cancelled_work["status"] == "done"
    assert cancelled_work["failure_cause"] == "superseded_by_opt_out"
    blocked_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (queued_action["action_id"],)
    )
    assert blocked_action["status"] == "blocked"
    assert blocked_action["held_reason"] == "contact_opted_out"
    assert blocked_action["attempt_id"] is None
    assert blocked_action["receipt_id"] is None
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='follow_up'"
    )["c"] == 0
    assert len(harness.model.calls) == calls_before_opt_out

    # Dispatcher and work loop make zero contact sends after the opt-outs.
    service.dispatch_tick()
    service.run_until_idle()
    assert harness.services.mail.method_counts()["send"] == sends_before_opt_out
    assert harness.services.effect_counts()["mail"] == sends_before_opt_out
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE work_item_id=?",
        (follow_up_work["work_item_id"],),
    )["c"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM attempts WHERE action_id=?", (queued_action["action_id"],)
    )["c"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM receipts WHERE action_id=?", (queued_action["action_id"],)
    )["c"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == sends_before_opt_out

    # Later scheduler ticks do not queue a new follow-up for the opted-out contact.
    harness.clock.advance(hours=2)
    later = service.heartbeat_tick()
    assert "follow_ups" not in later
    assert later["model_calls"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'"
    )["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM scheduler_slots WHERE job_key LIKE 'follow_up:%'"
    )["c"] == 1
    service.dispatch_tick()
    assert harness.services.mail.method_counts()["send"] == sends_before_opt_out
    assert len(harness.model.calls) == calls_before_opt_out


# --------------------------------------------------------------------------- LOCAL-S04
def test_local_s04_duplicate_inbound_and_expired_lease_reject_stale_draft_and_reuse_original_cause(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(
        faults={"crash_after_lead"},
        routing="lead",
        settings_overrides={"lease_ttl_seconds": 30},
    )
    service = harness.service
    seed_prospect(service)

    event_metadata = {"product_id": "forge", "reply_purpose": "answer_pilot_staging_question"}
    first = service.ingest_event(
        make_event(
            "s04-inbound",
            "reply",
            event_id="evt-s04-inbound",
            text="Can you confirm the pilot staging plan?",
            metadata=event_metadata,
        ),
        harness.settings.source_token,
    )
    assert first["status"] == "accepted"
    work_id = first["work_item_id"]
    assert work_id

    duplicate = service.ingest_event(
        make_event(
            "s04-inbound",
            "reply",
            event_id="evt-s04-duplicate-delivery",
            text="Duplicate webhook delivery for the same event.",
            metadata=event_metadata,
        ),
        harness.settings.source_token,
    )
    assert duplicate["status"] == "deduplicated"
    assert duplicate.get("work_item_id") is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='inbound'"
    )["c"] == 1
    assert harness.model.calls == []

    crashed = service.process_next()
    assert crashed["status"] == "error"
    assert [call["kind"] for call in harness.model.calls] == ["lead.plan"]
    old_lease = harness.db.fetch_one(
        "SELECT * FROM leases WHERE prospect_id='synthetic-team' ORDER BY rowid DESC LIMIT 1"
    )
    assert old_lease["status"] == "active"
    old_run = harness.db.fetch_one("SELECT * FROM runs WHERE lease_id=?", (old_lease["lease_id"],))
    assert old_run["status"] == "running"

    # A duplicate delivery arriving while work is active is still a read-only no-op.
    duplicate_again = service.ingest_event(
        make_event(
            "s04-inbound",
            "reply",
            event_id="evt-s04-duplicate-delivery-2",
            text="Another duplicate webhook delivery.",
            metadata=event_metadata,
        ),
        harness.settings.source_token,
    )
    assert duplicate_again["status"] == "deduplicated"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 1

    harness.clock.advance(seconds=31)
    tick = service.heartbeat_tick()
    assert tick["expired_leases"] == 1
    assert tick["fenced_runs"] == 1
    assert tick["requeued_work_items"] == 1
    assert tick["model_calls"] == 0
    assert harness.db.fetch_one(
        "SELECT status FROM leases WHERE lease_id=?", (old_lease["lease_id"],)
    )["status"] == "expired"
    assert harness.db.fetch_one(
        "SELECT status FROM runs WHERE run_id=?", (old_run["run_id"],)
    )["status"] == "fenced"
    assert harness.db.fetch_one(
        "SELECT status FROM work_items WHERE work_item_id=?", (work_id,)
    )["status"] == "queued"

    stale_proposal = Proposal(
        proposal_id="prop-s04-stale",
        kind=ProposalKind.MESSAGE,
        agent_id="prospect_engagement",
        work_item_id=work_id,
        prospect_id="synthetic-team",
        template_id="reply_v1",
        recipient_id="synthetic-contact",
        action_type=ActionType.REPLY,
        claim_refs=["forge-c1"],
        free_text="Stale competing draft from the expired lease.",
    )
    rejected = service.commit_proposal(old_run["run_id"], stale_proposal)
    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "stale_lease"
    rejected_row = harness.db.fetch_one(
        "SELECT * FROM proposals WHERE proposal_id='prop-s04-stale'"
    )
    assert rejected_row["status"] == "rejected"
    assert rejected_row["rejected_reason"] == "stale_lease"
    assert rejected_row["work_item_id"] == work_id
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.services.mail.method_counts().get("send", 0) == 0
    assert any(
        item.get("event") == "proposal_rejected"
        and item.get("proposal_id") == "prop-s04-stale"
        and item.get("reason") == "stale_lease"
        and item.get("external_effect") is False
        for item in _trace_data(harness.db, "proposal")
    )

    # The replacement worker resumes the same work item and draft cause.
    model2 = harness.model.__class__()
    model2.program(
        "engagement.reply",
        {
            "proposal_kind": "message",
            "action_type": "reply",
            "template_id": "reply_v1",
            "recipient_id": "synthetic-contact",
            "claim_refs": ["forge-c1"],
            "free_text": "Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules.",
            "reason": "replacement reply for one inbound event",
        },
        count=1,
    )
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=model2,
        routing="lead",
    )
    resumed = restarted.service.process_next()
    assert resumed["status"] == "done"
    assert resumed["work_item_id"] == work_id
    assert [call["kind"] for call in model2.calls] == ["engagement.reply"]
    assert [call["kind"] for call in harness.model.calls] == ["lead.plan"]

    actions = harness.db.fetch_all("SELECT * FROM outbox_actions ORDER BY rowid")
    assert len(actions) == 1
    action = actions[0]
    expected_operation = "op-reply:evt-s04-inbound:answer_pilot_staging_question"
    expected_key = "reply:evt-s04-inbound:answer_pilot_staging_question"
    assert action["action_id"] != "prop-s04-stale"
    assert action["work_item_id"] == work_id
    assert action["operation_id"] == expected_operation
    assert action["outbox_key"] == expected_key
    assert action["cause"] == expected_key
    assert action["status"] == "eligible"
    proposals = harness.db.fetch_all("SELECT * FROM proposals ORDER BY rowid")
    assert len(proposals) == 2
    assert {row["status"] for row in proposals} == {"rejected", "committed"}
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 0

    dispatched = restarted.service.dispatch_tick()
    assert dispatched["dispatched"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    sent = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert sent["status"] in {"sent", "reconciled"}
    assert sent["receipt_id"]
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1

    # Replaying dispatch and work adds no second business cause or effect.
    assert restarted.service.dispatch_tick()["dispatched"] == 0
    assert restarted.service.process_next() is None
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
