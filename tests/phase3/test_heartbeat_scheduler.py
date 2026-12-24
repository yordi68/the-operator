"""Phase 3 heartbeat/scheduler and recovery tests."""
from __future__ import annotations

import json
from datetime import timedelta

from operator_agent.contracts import InboundEvent, parse_owner_command
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import iso


def _pending_approval_for(db, action_type: str):
    action = db.fetch_one("SELECT * FROM outbox_actions WHERE action_type=?", (action_type,))
    assert action is not None
    approval = db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'", (action["action_id"],)
    )
    assert approval is not None
    return action, approval


def _approve(service, approval, command_id="cmd-approve"):
    return service.submit_owner_command(
        parse_owner_command(
            {
                "command_id": command_id,
                "type": "approve_action",
                "issued_at": service._now().isoformat(),
                "approval_id": approval["approval_id"],
                "payload_hash": approval["payload_hash"],
                "registry_version": approval["registry_version"],
            }
        ),
        service.settings.owner_token,
    )


def test_idle_heartbeat_makes_zero_model_calls_and_enqueues_nothing(
    make_harness, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    tick = harness.service.heartbeat_tick()
    assert tick == {
        "expired_approvals": 0,
        "expired_leases": 0,
        "fenced_runs": 0,
        "requeued_work_items": 0,
        "model_calls": 0,
    }
    assert harness.model.calls == []
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 0
    second = harness.service.heartbeat_tick()
    assert second == tick


def test_due_follow_up_is_enqueued_once_per_slot_without_model_calls(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"follow_up_delay_hours": 1, "weekly_report_interval_days": 30})
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event("fu-new", "new_prospect", event_id="evt-fu-new"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 1
    opp = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id='synthetic-team'")
    due = opp["next_follow_up_at"]
    assert due

    harness.clock.advance(minutes=59)
    before_calls = len(harness.model.calls)
    assert service.heartbeat_tick()["model_calls"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 0
    assert len(harness.model.calls) == before_calls

    harness.clock.advance(minutes=1)
    tick = service.heartbeat_tick()
    assert tick["follow_ups"] == 1
    assert tick["model_calls"] == 0
    assert len(harness.model.calls) == before_calls
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 1
    slot = harness.db.fetch_one(
        "SELECT * FROM scheduler_slots WHERE job_key LIKE 'follow_up:%' ORDER BY rowid DESC LIMIT 1"
    )
    assert slot is not None
    assert slot["due_at"] == due
    assert slot["status"] == "queued"
    assert slot["work_item_id"]

    duplicate = service.heartbeat_tick()
    assert "follow_ups" not in duplicate
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 1
    assert len(harness.model.calls) == before_calls

    # Processing the follow-up dispatches one message and schedules the next slot.
    service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 2
    opp_after = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id='synthetic-team'")
    assert int(json.loads(opp_after["fields"])["follow_up_count"]) == 1
    assert opp_after["next_follow_up_at"] is not None
    assert opp_after["next_follow_up_at"] != due


def test_pending_approval_defers_follow_up_then_releases_it_after_owner_decision(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"follow_up_delay_hours": 1})
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "defer-quote",
            "reply",
            event_id="evt-defer-quote",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()
    _, approval = _pending_approval_for(harness.db, "quote")
    due = iso(harness.clock.now() + timedelta(minutes=1))
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE opportunities SET next_follow_up_at=? WHERE prospect_id='synthetic-team'",
            (due,),
        )
    harness.clock.advance(seconds=61)
    tick = service.heartbeat_tick()
    assert tick.get("deferred_jobs") == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM scheduler_slots WHERE status='deferred_pending_approval'")["c"] == 1

    # A second tick while still pending does not duplicate the deferred slot.
    assert service.heartbeat_tick().get("deferred_jobs") is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM scheduler_slots")["c"] == 1

    rejected = service.submit_owner_command(
        parse_owner_command(
            {
                "command_id": "reject-quote",
                "type": "reject_approval",
                "issued_at": harness.clock.now().isoformat(),
                "approval_id": approval["approval_id"],
                "reason": "owner declined quote",
            }
        ),
        harness.settings.owner_token,
    )
    assert rejected["status"] == "applied"
    tick_after = service.heartbeat_tick()
    assert tick_after["follow_ups"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 1


def test_stale_opportunity_with_open_obligation_enqueues_once(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(
        settings_overrides={"stale_opportunity_hours": 2, "weekly_report_interval_days": 30}
    )
    service = harness.service
    seed_prospect(service)
    old = iso(harness.clock.now() - timedelta(hours=3))
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE opportunities SET stage='contacted', next_follow_up_at=NULL, updated_at=? "
            "WHERE prospect_id='synthetic-team'",
            (old,),
        )
        conn.execute(
            "INSERT INTO commitments(commitment_id, prospect_id, work_item_id, text, source_receipt_id, "
            "source_message, status, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("com-stale", "synthetic-team", None, "send the requested security note", None, None, "open", old),
        )
    tick = service.heartbeat_tick()
    assert tick["stale_opportunities"] == 1
    assert tick["model_calls"] == 0
    assert harness.model.calls == []
    work = harness.db.fetch_one("SELECT * FROM work_items WHERE purpose='follow_up'")
    assert work is not None
    payload = json.loads(work["payload"])
    assert payload["stale"] is True
    assert payload["scheduled_reason"] == "stale_open_obligation"
    assert service.heartbeat_tick().get("stale_opportunities") is None
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 1


def test_delivery_status_check_is_due_once_and_schedules_one_status_update(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(
        settings_overrides={"delivery_status_check_interval_hours": 1, "weekly_report_interval_days": 30}
    )
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "delivery-check",
            "reply",
            event_id="evt-delivery-check",
            text="We accept the pilot; the one agreed backlog item works for us.",
            metadata={},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()
    _, approval = _pending_approval_for(harness.db, "pilot_order")
    _approve(service, approval, "approve-pilot-check")
    assert service.dispatch_tick()["dispatched"] == 1
    order = harness.db.fetch_one("SELECT * FROM delivery_orders")
    assert order["status"] == "accepted"
    calls_before = len(harness.model.calls)

    harness.clock.advance(hours=1)
    tick = service.heartbeat_tick()
    assert tick["delivery_status_checks"] == 1
    assert tick["model_calls"] == 0
    assert len(harness.model.calls) == calls_before
    assert "status_updates" not in tick
    duplicate = service.heartbeat_tick()
    assert "delivery_status_checks" not in duplicate

    harness.services.delivery.set_status(order["order_id"], "delivered")
    harness.clock.advance(hours=1)
    order_count_before = harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM work_items WHERE purpose='pilot_status_update'"
    )["c"]
    changed = service.heartbeat_tick()
    assert changed["delivery_status_checks"] == 1
    assert changed["status_updates"] == 1
    assert changed["model_calls"] == 0
    assert len(harness.model.calls) == calls_before
    order_after = harness.db.fetch_one("SELECT * FROM delivery_orders WHERE order_id=?", (order["order_id"],))
    assert order_after["status"] == "delivered"
    status_work = harness.db.fetch_all(
        "SELECT * FROM work_items WHERE purpose='pilot_status_update' ORDER BY rowid"
    )
    assert len(status_work) == order_count_before + 1
    assert json.loads(status_work[-1]["payload"])["latest_event"]["metadata"]["status"] == "delivered"
    assert json.loads(status_work[-1]["payload"])["scheduled_reason"] == "delivery_status_changed"
    assert service.heartbeat_tick().get("delivery_status_checks") is None

    service.run_until_idle()
    outbound = harness.db.fetch_all(
        "SELECT * FROM messages WHERE direction='outbound' ORDER BY rowid"
    )
    assert any("delivered" in row["body"].lower() for row in outbound)
    assert harness.services.effect_counts()["delivery"] == 1


def test_delivery_status_lookup_outage_defers_slot_then_recovers(
    make_harness, make_event, seed_prospect
):
    from operator_agent.contracts import FaultMode

    harness = make_harness(
        settings_overrides={"delivery_status_check_interval_hours": 1, "weekly_report_interval_days": 30}
    )
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event(
            "delivery-check-outage",
            "reply",
            event_id="evt-delivery-check-outage",
            text="We accept the pilot; the one agreed backlog item works for us.",
            metadata={},
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action, approval = _pending_approval_for(harness.db, "pilot_order")
    _approve(service, approval, "approve-pilot-outage")
    assert service.dispatch_tick()["dispatched"] == 1
    harness.services.delivery.program_fault("order_status", FaultMode.FAIL_LOOKUP, count=1)
    harness.clock.advance(hours=1)
    deferred = service.heartbeat_tick()
    assert deferred["deferred_jobs"] == 1
    assert "delivery_status_checks" not in deferred
    slot = harness.db.fetch_one(
        "SELECT * FROM scheduler_slots WHERE job_key LIKE 'delivery_status_check:%' ORDER BY rowid DESC LIMIT 1"
    )
    assert slot is not None and slot["status"] == "deferred"
    retried = service.heartbeat_tick()
    assert retried["delivery_status_checks"] == 1
    assert retried["model_calls"] == 0


def test_weekly_owner_report_is_scheduled_once_per_week_slot(
    make_harness, seed_prospect
):
    harness = make_harness(settings_overrides={"weekly_report_interval_days": 7})
    service = harness.service
    seed_prospect(service)
    assert service.heartbeat_tick()["model_calls"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='weekly_report'")["c"] == 0
    harness.clock.advance(days=7)
    tick = service.heartbeat_tick()
    assert tick["weekly_reports"] == 1
    assert tick["model_calls"] == 0
    duplicate = service.heartbeat_tick()
    assert "weekly_reports" not in duplicate
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='weekly_report'")["c"] == 1
    service.run_until_idle()
    proposal = harness.db.fetch_one("SELECT * FROM proposals WHERE kind='owner_report'")
    assert proposal is not None and proposal["status"] == "committed"


def test_stopped_heartbeat_enqueues_nothing_and_resume_schedules_due_work(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"follow_up_delay_hours": 1, "weekly_report_interval_days": 30})
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event("stop-hb-new", "new_prospect", event_id="evt-stop-hb-new"),
        harness.settings.source_token,
    )
    service.run_until_idle()
    harness.clock.advance(hours=1)
    stopped = service.stop(credential=harness.settings.owner_token, reason="pause scheduler")
    assert stopped["stopped"] is True
    before = len(harness.model.calls)
    tick = service.heartbeat_tick()
    assert tick["stopped"] is True
    assert tick["follow_ups"] == 0 if "follow_ups" in tick else True
    assert "follow_ups" not in tick
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'")["c"] == 0
    assert len(harness.model.calls) == before
    resumed = service.resume(credential=harness.settings.owner_token, reason="resume scheduler")
    assert resumed["stopped"] is False
    after = service.heartbeat_tick()
    assert after["follow_ups"] == 1
    assert after["model_calls"] == 0


def test_stale_held_spend_reservation_is_released_without_blocking_active_run(
    make_harness, seed_prospect
):
    harness = make_harness(settings_overrides={"lease_ttl_seconds": 30})
    service = harness.service
    seed_prospect(service)
    old = iso(harness.clock.now() - timedelta(seconds=60))
    with harness.db.transaction() as conn:
        conn.execute(
            "INSERT INTO spend_reservations(reservation_id, agent_id, day, amount_usd, reserved_at, status, model) "
            "VALUES(?,?,?,?,?,?,?)",
            ("res-stale", "lead", "2026-12-23", 0.2, old, "held", "scripted-operator-v1"),
        )
    tick = service.heartbeat_tick()
    assert tick["released_spend_reservations"] == 1
    row = harness.db.fetch_one("SELECT * FROM spend_reservations WHERE reservation_id='res-stale'")
    assert row["status"] == "released"
    assert row["actual_usd"] == 0.0
    assert "released_spend_reservations" not in service.heartbeat_tick()
