"""Phase 3 audit-hardening regressions."""
from __future__ import annotations

import json
import threading
import time
from datetime import timedelta

import pytest

from operator_agent.contracts import parse_owner_command
from operator_agent.contracts.common import FaultMode
from operator_agent.core.auth import UnauthorizedError


def _owner(service, command_id, command_type, **fields):
    payload = {
        "command_id": command_id,
        "type": command_type,
        "issued_at": service._now().isoformat(),
    }
    payload.update(fields)
    return service.submit_owner_command(
        parse_owner_command(payload), service.settings.owner_token
    )


def _approval_for(db, action_id):
    return db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'", (action_id,)
    )


def _approve_fields(approval):
    return {
        "approval_id": approval["approval_id"],
        "payload_hash": approval["payload_hash"],
        "registry_version": approval["registry_version"],
    }


def test_template_version_change_invalidates_existing_action_and_approval(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    _owner(
        service,
        "approve-custom-template",
        "approve_template",
        template_id="custom_reply_v1",
        template_kind="reply",
        subject_template="Re: {subject}",
        body_template="Hi {first_name},\n\n{free_text}\n\n{claim_block}\n\nBest",
        allowed_free_text=True,
        requires_approval=True,
    )
    harness.model.program(
        "engagement.reply",
        {
            "proposal_kind": "message",
            "action_type": "reply",
            "template_id": "custom_reply_v1",
            "recipient_id": "synthetic-contact",
            "claim_refs": ["forge-c1"],
            "free_text": "Reply through template v1.",
            "reason": "template test",
        },
        count=1,
    )
    service.ingest_event(
        make_event("tpl-reply", "reply", event_id="evt-tpl-reply", text="Can you tell me more?"),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action["status"] == "pending_approval"
    approval = _approval_for(harness.db, action["action_id"])
    assert json.loads(action["payload"])["template_version"] == "1.0.0"

    changed = _owner(
        service,
        "change-custom-template",
        "approve_template",
        template_id="custom_reply_v1",
        template_kind="reply",
        subject_template="Re: {subject}",
        body_template="Hi {first_name},\n\n{free_text}\n\nChanged template body.\n\n{claim_block}",
        allowed_free_text=True,
        requires_approval=True,
    )
    assert changed["version"] == "1.1.0"
    assert action["action_id"] in changed["invalidated_actions"]
    held = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert held["status"] == "held"
    assert held["held_reason"] == "template_version_changed"
    stale_approval = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE approval_id=?", (approval["approval_id"],)
    )
    assert stale_approval["status"] == "stale"
    assert service.dispatch_tick()["dispatched"] == 0
    assert harness.services.effect_counts()["mail"] == 0


def test_status_update_requires_matching_confirmed_order_and_status(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"follow_up_delay_hours": 1})
    service = harness.service
    seed_prospect(service)
    harness.model.program(
        "pilot.status_update",
        {
            "proposal_kind": "status_update",
            "action_type": "status_update",
            "template_id": "status_update_v1",
            "recipient_id": "synthetic-contact",
            "claim_refs": [],
            "free_text": "Your order is delivered.",
            "payload": {"order_id": "NO-SUCH-ORDER", "status": "delivered"},
            "reason": "unverified status",
        },
        count=1,
    )
    work = service.enqueue_work(
        purpose="pilot_status_update",
        cause_key="pilot-status-unverified",
        prospect_id="synthetic-team",
        opportunity_id="opp-synthetic-team",
        payload={
            "prospect_id": "synthetic-team",
            "contact_id": "synthetic-contact",
            "order_id": "NO-SUCH-ORDER",
        },
    )
    assert work["created"] is True
    processed = service.process_next()
    assert processed["status"] == "done"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='proposal'")
    ]
    assert any(data.get("reason") == "status_update_not_receipt_backed" for data in traces)


def test_fact_replacement_invalidates_pending_draft_and_summary(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    service.remember_fact(
        scope="prospect",
        scope_id="synthetic-team",
        key="thread_summary",
        value="old summary with obsolete fact",
        source="test",
    )
    service.ingest_event(
        make_event(
            "fact-quote",
            "reply",
            event_id="evt-fact-quote",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='quote'")
    assert action["status"] == "pending_approval"
    result = _owner(
        service,
        "replace-fact-2",
        "replace_fact",
        scope="prospect",
        scope_id="synthetic-team",
        key="fact:note",
        value="corrected fact",
        source_note="owner verified",
    )
    assert result["status"] == "applied"
    assert action["action_id"] in result["invalidated_actions"]
    held = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert held["status"] == "held"
    assert held["held_reason"] == "fact_replaced"
    summary = harness.db.fetch_one(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='synthetic-team' "
        "AND key='forgotten' AND tombstone=1"
    )
    assert summary is not None
    assert service.dispatch_tick()["dispatched"] == 0
    assert harness.services.effect_counts()["mail"] == 0


def test_stakeholder_scope_authority_and_owner_override_are_enforced(
    make_harness, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    with pytest.raises(Exception):
        service.submit_owner_command(
            parse_owner_command(
                {
                    "command_id": "stakeholder-product-scope",
                    "type": "stakeholder_answer",
                    "issued_at": harness.clock.now().isoformat(),
                    "topic": "pricing",
                    "question": "What about product scope?",
                    "answer": "Change product rules.",
                    "scope": "product:forge",
                    "activate_as_rule": False,
                }
            ),
            harness.settings.stakeholder_token,
        )
    ok = service.submit_owner_command(
        parse_owner_command(
            {
                "command_id": "stakeholder-business-scope",
                "type": "stakeholder_answer",
                "issued_at": harness.clock.now().isoformat(),
                "topic": "pricing",
                "question": "What pricing rule?",
                "answer": "List price only.",
                "scope": "business",
                "activate_as_rule": True,
            }
        ),
        harness.settings.stakeholder_token,
    )
    assert ok["status"] == "applied"
    assert service.registry.owner().version != "1.0.0"
    owner_answer = _owner(
        service,
        "owner-answer-product",
        "stakeholder_answer",
        topic="pricing",
        question="Owner product rule?",
        answer="Product pricing remains list price only.",
        scope="product:forge",
        activate_as_rule=True,
    )
    assert owner_answer["status"] == "applied"


def test_forgotten_contact_cannot_be_edited_or_contacted_again(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event(
            "forget-reply",
            "reply",
            event_id="evt-forget-reply",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='quote'")
    assert action["status"] == "pending_approval"
    forget_cmd = parse_owner_command(
        {
            "command_id": "forget-contact-hard",
            "type": "forget_subject",
            "issued_at": harness.clock.now().isoformat(),
            "scope": "contact",
            "scope_id": "synthetic-contact",
            "reason": "verified forget",
        }
    )
    result = service.submit_owner_command(forget_cmd, harness.settings.owner_token)
    assert result["scrub_status"] == "complete"
    held = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert held["status"] == "held"
    assert held["held_reason"] == "subject_forgotten"
    approval = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=?", (action["action_id"],)
    )
    assert approval["status"] == "stale"
    with pytest.raises(Exception):
        _owner(
            service,
            "edit-forgotten-draft",
            "edit_draft",
            action_id=action["action_id"],
            new_free_text="Try to revive forgotten draft.",
        )
    # Replaying the same forbid command is idempotent after scrubbing.
    replay = service.submit_owner_command(forget_cmd, harness.settings.owner_token)
    assert replay["scrub_status"] == "complete"
    assert replay["tombstone_id"] == result["tombstone_id"]
    # A conflicting payload under the same command id is rejected.
    with pytest.raises(Exception):
        service.submit_owner_command(
            parse_owner_command(
                {
                    "command_id": "forget-contact-hard",
                    "type": "forget_subject",
                    "issued_at": harness.clock.now().isoformat(),
                    "scope": "prospect",
                    "scope_id": "synthetic-team",
                    "reason": "different payload",
                }
            ),
            harness.settings.owner_token,
        )
    # A later reply cannot generate work or send to the forgotten contact.
    later = service.ingest_event(
        make_event(
            "after-forget",
            "reply",
            event_id="evt-after-forget",
            text="Are you still there?",
        ),
        harness.settings.source_token,
    )
    assert later["status"] == "accepted"
    assert later.get("work_item_id") is None
    assert service.dispatch_tick()["dispatched"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    contact = harness.db.fetch_one("SELECT * FROM contacts WHERE contact_id='synthetic-contact'")
    assert contact["consent"] == "forgotten"


def test_delivery_check_crash_left_checking_slot_is_retried_and_stop_before_lookup(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(
        settings_overrides={
            "delivery_status_check_interval_hours": 1,
            "weekly_report_interval_days": 30,
            "lease_ttl_seconds": 30,
        }
    )
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event(
            "delivery-stale",
            "reply",
            event_id="evt-delivery-stale",
            text="We accept the pilot; the one agreed backlog item works for us.",
            metadata={},
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='pilot_order'")
    approval = _approval_for(harness.db, action["action_id"])
    _owner(service, "approve-delivery-stale", "approve_action", **_approve_fields(approval))
    assert service.dispatch_tick()["dispatched"] == 1
    order = harness.db.fetch_one("SELECT * FROM delivery_orders")
    harness.clock.advance(hours=1)
    old_iso = (harness.clock.now() - timedelta(seconds=60)).isoformat()
    due_at = (harness.clock.now()).isoformat()
    with harness.db.transaction() as conn:
        conn.execute(
            "INSERT INTO scheduler_slots(job_key, due_at, status, created_at, work_item_id) VALUES(?,?,?,?,NULL)",
            (f"delivery_status_check:{order['order_id']}:{due_at}", due_at, "checking", old_iso),
        )
    tick = service.heartbeat_tick()
    assert tick["delivery_status_checks"] == 1

    # Stop after slots are claimed but before the adapter lookup must defer, not call provider.
    harness.services.delivery.calls.clear()
    harness.clock.advance(hours=1)
    original_is_stopped = service.is_stopped
    state = {"calls": 0}

    def stop_on_second_check():
        state["calls"] += 1
        return state["calls"] >= 2

    service.is_stopped = stop_on_second_check
    try:
        deferred = service.heartbeat_tick()
    finally:
        service.is_stopped = original_is_stopped
    assert deferred.get("deferred_jobs", 0) >= 1
    assert deferred["model_calls"] == 0
    # No order_status call should have happened while stopped; repeat after resume succeeds.
    assert service.heartbeat_tick()["delivery_status_checks"] == 1


def test_fenced_model_call_settles_incurred_usage_instead_of_releasing(
    make_harness, make_event, seed_prospect, pausing_model_cls
):
    model = pausing_model_cls()
    harness = make_harness(model=model)
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "spend-fence",
            "reply",
            event_id="evt-spend-fence",
            text="Can you tell me more about scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    outcome = {}

    def run_work():
        outcome["value"] = service.process_next()

    thread = threading.Thread(target=run_work)
    thread.start()
    assert model.entered.wait(timeout=5)
    service.stop(credential=harness.settings.owner_token, reason="wall-clock stop")
    model.release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert outcome["value"]["status"] == "fenced"
    reservations = harness.db.fetch_all("SELECT * FROM spend_reservations")
    assert len(reservations) == 1
    assert reservations[0]["status"] == "settled"
    assert reservations[0]["actual_usd"] > 0
    ledger = harness.db.fetch_all("SELECT * FROM spend_ledger")
    assert len(ledger) == 1 and ledger[0]["cost_usd"] > 0
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0


def test_dispatch_persists_attempt_control_version_and_fences_after_accept(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event(
            "dispatch-fence",
            "reply",
            event_id="evt-dispatch-fence",
            text="Can you tell me more about scope?",
        ),
        harness.settings.source_token,
    )
    assert service.process_next()["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action["status"] == "eligible"
    original_invoke = service._invoke_adapter

    def invoke_then_stop(action_row, payload, provider_key):
        result = original_invoke(action_row, payload, provider_key)
        service.stop(credential=harness.settings.owner_token, reason="stop after accept")
        return result

    service._invoke_adapter = invoke_then_stop
    try:
        report = service.dispatch_tick()
    finally:
        service._invoke_adapter = original_invoke
    assert report["dispatched"] == 0
    assert report["ambiguous"] == 1
    attempt = harness.db.fetch_one("SELECT * FROM attempts WHERE action_id=?", (action["action_id"],))
    assert attempt["status"] == "ambiguous"
    assert attempt["control_version"] == 0
    assert attempt["error"] == "control_version_changed_after_accept"
    action_after = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert action_after["status"] == "ambiguous"
    assert action_after["held_reason"] == "control_version_changed_after_accept"
    assert action_after["receipt_id"] is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 1


def test_forget_scrubs_dispatched_receipt_approval_policy_and_run_rows(
    make_harness, make_event, seed_prospect, tmp_path
):
    marker = "DISPATCHED_FORGET_MARKER_7C2D"
    harness = make_harness()
    service = harness.service
    seed_prospect(
        service,
        company=marker,
        contacts=[
            {
                "contact_id": "synthetic-contact",
                "name": f"{marker} Person",
                "role": "Lead",
                "email": "private@market.example",
                "consent": "unknown",
            }
        ],
    )
    service.ingest_event(
        make_event(
            "forget-dispatched",
            "reply",
            event_id="evt-forget-dispatched",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='quote'")
    approval = _approval_for(harness.db, action["action_id"])
    _owner(service, "approve-forget-quote", "approve_action", **_approve_fields(approval))
    assert service.dispatch_tick()["dispatched"] == 1
    with harness.db.transaction() as conn:
        conn.execute("UPDATE receipts SET payload=?", (json.dumps({"note": marker}),))
        conn.execute("UPDATE approvals SET reason=?", (marker,))
        conn.execute("UPDATE policy_decisions SET origin=?", (json.dumps({"note": marker}),))
        conn.execute(
            "UPDATE runs SET payload=? WHERE work_item_id IN (SELECT work_item_id FROM work_items)",
            (json.dumps({"note": marker}),),
        )

    result = _owner(
        service,
        "forget-dispatched-prospect",
        "forget_subject",
        scope="prospect",
        scope_id="synthetic-team",
        reason="verified deletion",
    )
    assert result["scrub_status"] == "complete"
    receipt = harness.db.fetch_one("SELECT * FROM receipts")
    assert marker not in (receipt["payload"] or "")
    assert receipt["recipient"] == "[forgotten]"
    assert json.loads(receipt["payload"]) == {"forgotten": True}
    approval_after = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE approval_id=?", (approval["approval_id"],)
    )
    assert approval_after["reason"] == "[forgotten]"
    for row in harness.db.fetch_all("SELECT origin FROM policy_decisions"):
        assert marker not in (row["origin"] or "")
    for row in harness.db.fetch_all("SELECT payload FROM runs"):
        assert marker not in (row["payload"] or "")
    assert marker.encode() not in b"\n".join(
        path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and (path.suffix.startswith(".sqlite") or path.suffix in {".wal", ".shm"})
    )


def test_pending_redaction_job_is_durable_and_retried_by_heartbeat(
    make_harness, seed_prospect, monkeypatch
):
    import operator_agent.worker.service as service_module

    marker = "RETRY_FORGET_MARKER_4E91"
    harness = make_harness()
    service = harness.service
    seed_prospect(service, company=marker)
    original_scrub = service_module.scrub_files

    def fail_scrub(*args, **kwargs):
        raise RuntimeError("artifact volume unavailable")

    monkeypatch.setattr(service_module, "scrub_files", fail_scrub)
    result = _owner(
        service,
        "forget-retry-prospect",
        "forget_subject",
        scope="prospect",
        scope_id="synthetic-team",
        reason="retry deletion",
    )
    assert result["scrub_status"] == "pending"
    job = harness.db.fetch_one(
        "SELECT * FROM redaction_jobs WHERE command_id='forget-retry-prospect'"
    )
    assert job["status"] == "pending"
    assert job["terms"] != "[]"
    assert job["attempts"] == 1
    monkeypatch.setattr(service_module, "scrub_files", original_scrub)
    tick = service.heartbeat_tick()
    assert tick["redaction_jobs_retried"] == 1
    job_after = harness.db.fetch_one(
        "SELECT * FROM redaction_jobs WHERE command_id='forget-retry-prospect'"
    )
    assert job_after["status"] == "complete"
    assert job_after["terms"] == "[]"
    assert job_after["attempts"] == 2
    stored = harness.db.fetch_one(
        "SELECT result FROM owner_commands WHERE command_id='forget-retry-prospect'"
    )
    assert json.loads(stored["result"])["scrub_status"] == "complete"
    assert "redaction_jobs_retried" not in service.heartbeat_tick()


def test_heartbeat_skips_malformed_opportunity_rows_and_dedups_spend_deferrals(
    make_harness, seed_prospect
):
    harness = make_harness(settings_overrides={"follow_up_delay_hours": 1})
    service = harness.service
    seed_prospect(service)
    now_iso = harness.clock.now().isoformat()
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE opportunities SET fields='not-json', next_follow_up_at=? "
            "WHERE prospect_id='synthetic-team'",
            (now_iso,),
        )
        conn.execute(
            "INSERT INTO work_items(work_item_id, prospect_id, cause_key, purpose, status, payload, "
            "created_at, updated_at, failure_cause) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "work-spend-churn",
                None,
                "churn:test",
                "reply",
                "deferred",
                "{}",
                now_iso,
                now_iso,
                f"spend:total_limit:owner={service.registry.owner().version}:day={harness.clock.now().date().isoformat()}",
            ),
        )
    tick = service.heartbeat_tick()
    assert tick["model_calls"] == 0
    assert "requeued_deferred" not in tick
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 0
    work = harness.db.fetch_one(
        "SELECT status FROM work_items WHERE work_item_id='work-spend-churn'"
    )
    assert work["status"] == "deferred"
    skipped = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='heartbeat'")
    ]
    assert any(
        item.get("event") == "scheduler_row_skipped"
        and item.get("reason") == "malformed_fields"
        and item.get("model_calls") == 0
        for item in skipped
    )
    # A changed owner registry version makes the deferred item retryable.
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE work_items SET failure_cause=? WHERE work_item_id='work-spend-churn'",
            ("spend:total_limit:owner=0.9.0:day=2000-01-01",),
        )
    assert service.heartbeat_tick()["requeued_deferred"] == 1
    work = harness.db.fetch_one(
        "SELECT status FROM work_items WHERE work_item_id='work-spend-churn'"
    )
    assert work["status"] == "queued"
