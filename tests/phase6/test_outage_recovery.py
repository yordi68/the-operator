"""P0-07: temporary failures retry with backoff, held work is re-drivable,
and a raising delivery is retried on redelivery instead of being marked done.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from operator_agent.contracts import FaultMode
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.config import Settings
from operator_agent.api import create_app
from operator_agent.simhours_mcp.world_services import WorldServices


def _queue_action(harness, make_event, seed_prospect):
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event(
            "outage-reply",
            "reply",
            event_id="evt-outage-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    assert harness.service.process_next()["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] == "eligible"
    return action


def test_transient_send_failures_retry_with_backoff_and_send_once(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault("send", FaultMode.FAIL_BEFORE_ACCEPT, count=3)

    first = harness.service.dispatch_tick()
    assert first["errors"] == 1
    after_first = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert after_first["status"] == "eligible"
    assert after_first["held_reason"] is None
    assert after_first["dispatch_after"] <= harness.clock.now().isoformat()
    assert harness.services.mail.method_counts()["send"] == 1

    # After repeated temporary failures the retry backs off instead of
    # retrying in a tight loop or holding the action.
    second = harness.service.dispatch_tick()
    assert second["errors"] == 1
    after_second = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert after_second["status"] == "eligible"
    assert after_second["held_reason"] is None
    assert after_second["dispatch_after"] > harness.clock.now().isoformat()
    first_retry_gap = (
        datetime.fromisoformat(after_second["dispatch_after"]) - harness.clock.now()
    ).total_seconds()
    assert first_retry_gap > 0
    assert harness.services.mail.method_counts()["send"] == 2

    # No immediate retry storm: the backoff is respected at the same clock.
    assert harness.service.dispatch_tick()["errors"] == 0
    assert harness.services.mail.method_counts()["send"] == 2

    # The third temporary failure still leaves the action retryable, with a
    # larger backoff and no permanent held status.
    harness.clock.advance(hours=1)
    harness.service.dispatch_tick()
    row = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert row["status"] == "eligible"
    assert row["held_reason"] is None
    assert row["dispatch_after"] > harness.clock.now().isoformat()
    second_retry_gap = (
        datetime.fromisoformat(row["dispatch_after"]) - harness.clock.now()
    ).total_seconds()
    assert second_retry_gap > first_retry_gap
    assert harness.services.mail.method_counts()["send"] == 3

    # After the outage, the same action is delivered exactly once.
    harness.clock.advance(hours=1)
    final = harness.service.dispatch_tick()
    assert final["dispatched"] == 1
    done = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert done["status"] in {"sent", "reconciled"}
    assert done["receipt_id"]
    assert harness.services.mail.method_counts()["send"] == 4
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1


def test_temporary_lookup_exception_retries_with_backoff_and_never_resends(
    make_harness, make_event, seed_prospect, monkeypatch
):
    harness = make_harness()
    action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault(
        "send", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1
    )
    assert harness.service.dispatch_tick()["ambiguous"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.services.mail.method_counts()["send"] == 1

    original_lookup = harness.services.mail.lookup
    calls = {"count": 0}

    def flaky_lookup(key):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("gateway temporarily unavailable")
        return original_lookup(key)

    monkeypatch.setattr(harness.services.mail, "lookup", flaky_lookup)
    held = harness.service.dispatch_tick()
    assert held["reconciliation_indeterminate"] == 1
    assert held["reconciled"] == 0
    row = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert row["status"] in {"held", "ambiguous"}
    assert row["receipt_id"] is None
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1

    # A later tick retries the lookup (the action is not stranded) and
    # reconciles from the provider lookup rather than resending.
    harness.clock.advance(hours=1)
    recovered = harness.service.dispatch_tick()
    assert calls["count"] == 2
    assert recovered["reconciled"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    final = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert final["status"] == "reconciled"
    receipt = harness.db.fetch_one(
        "SELECT * FROM receipts WHERE receipt_id=?", (final["receipt_id"],)
    )
    assert receipt["source"] == "lookup"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1


def test_held_retryable_action_can_be_redriven_without_duplicate_send(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault("send", FaultMode.FAIL_BEFORE_ACCEPT, count=1)
    harness.service.dispatch_tick()
    # Simulate an action stranded in the legacy permanent held state.
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE outbox_actions SET status='held', held_reason='max_attempts_exceeded', "
            "dispatch_after=NULL WHERE action_id=?",
            (action["action_id"],),
        )

    redriven = harness.service.redrive_held_actions()
    assert redriven["redriven"] == 1
    row = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert row["status"] == "eligible"
    assert row["held_reason"] is None

    dispatched = harness.service.dispatch_tick()
    assert dispatched["dispatched"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1


def test_ambiguous_outcome_is_looked_up_before_redrive_or_resend(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    action = _queue_action(harness, make_event, seed_prospect)
    harness.services.mail.program_fault(
        "send", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1
    )
    assert harness.service.dispatch_tick()["ambiguous"] == 1
    # An operator redrive must not blindly resend an unknown outcome; it
    # schedules reconciliation by lookup instead.
    redriven = harness.service.redrive_held_actions(action_ids=[action["action_id"]])
    assert redriven["requeued_for_lookup"] == 1
    reconciled = harness.service.dispatch_tick()
    assert reconciled["reconciled"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1


def _pending_quote_harness(
    make_harness, make_event, seed_prospect, *, db_name="operator.sqlite"
):
    harness = make_harness(
        db_name=db_name,
        settings_overrides={"weekly_report_interval_days": 30},
    )
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event(
            "approval-outage",
            "reply",
            event_id="evt-approval-outage",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    assert harness.service.process_next()["status"] == "done"
    request = harness.db.fetch_one(
        "SELECT * FROM approval_requests WHERE status NOT IN ('cancelled') ORDER BY rowid DESC LIMIT 1"
    )
    assert request is not None
    assert request["status"] == "eligible"
    return harness, request


def test_approval_request_transient_failures_retry_with_backoff_past_three(
    make_harness, make_event, seed_prospect
):
    harness, request = _pending_quote_harness(make_harness, make_event, seed_prospect)
    harness.services.approvals.program_fault(
        "notify", FaultMode.FAIL_BEFORE_ACCEPT, count=4
    )
    first = harness.service.dispatch_tick()
    assert first["errors"] == 0
    row = harness.db.fetch_one(
        "SELECT * FROM approval_requests WHERE approval_id=?", (request["approval_id"],)
    )
    assert row["status"] == "eligible"
    assert row["attempts"] == 1
    notify_count = harness.services.approvals.method_counts()["notify"]
    assert notify_count == 1

    # The first failure backs off; the same clock tick must not retry.
    harness.service.dispatch_tick()
    assert harness.services.approvals.method_counts()["notify"] == notify_count

    for _ in range(3):
        harness.clock.advance(hours=1)
        harness.service.dispatch_tick()
        row = harness.db.fetch_one(
            "SELECT * FROM approval_requests WHERE approval_id=?",
            (request["approval_id"],),
        )
        # Three failed attempts must not permanently hold the request.
        assert row["status"] != "held"
        assert row["last_error"]
    assert harness.services.approvals.method_counts()["notify"] == 4

    harness.clock.advance(hours=1)
    harness.service.dispatch_tick()
    sent = harness.db.fetch_one(
        "SELECT * FROM approval_requests WHERE approval_id=?", (request["approval_id"],)
    )
    assert sent["status"] == "sent"
    assert sent["provider_ref"]
    assert harness.services.approvals.method_counts()["notify"] == 5
    assert harness.services.effect_counts()["approvals"] == 1


def test_approval_request_ambiguous_outcome_is_looked_up_not_renotified(
    make_harness, make_event, seed_prospect
):
    harness, request = _pending_quote_harness(make_harness, make_event, seed_prospect)
    harness.services.approvals.program_fault(
        "notify", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1
    )
    harness.service.dispatch_tick()
    ambiguous = harness.db.fetch_one(
        "SELECT * FROM approval_requests WHERE approval_id=?", (request["approval_id"],)
    )
    assert ambiguous["status"] == "attempted"
    assert harness.services.effect_counts()["approvals"] == 1
    notify_calls = harness.services.approvals.method_counts()["notify"]
    assert notify_calls == 1

    # The next tick must look up the accepted notification, not send again.
    lookup_before = harness.services.approvals.method_counts().get("lookup", 0)
    harness.clock.advance(minutes=5)
    harness.service.dispatch_tick()
    reconciled = harness.db.fetch_one(
        "SELECT * FROM approval_requests WHERE approval_id=?", (request["approval_id"],)
    )
    assert reconciled["status"] == "sent"
    assert reconciled["provider_ref"]
    assert harness.services.approvals.method_counts()["notify"] == notify_calls
    assert harness.services.approvals.method_counts().get("lookup", 0) > lookup_before
    assert harness.services.effect_counts()["approvals"] == 1

    # An indeterminate lookup keeps the request un-resent until it recovers.
    harness2, request2 = _pending_quote_harness(
        make_harness, make_event, seed_prospect, db_name="operator-2.sqlite"
    )
    harness2.services.approvals.program_fault(
        "notify", FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, count=1
    )
    harness2.service.dispatch_tick()
    harness2.services.approvals.program_fault(
        "lookup", FaultMode.INDETERMINATE_LOOKUP, count=2
    )
    for _ in range(2):
        harness2.clock.advance(minutes=1)
        harness2.service.dispatch_tick()
        row = harness2.db.fetch_one(
            "SELECT * FROM approval_requests WHERE approval_id=?",
            (request2["approval_id"],),
        )
        assert row["status"] == "attempted"
        assert row["provider_ref"] is None
    assert harness2.services.approvals.method_counts()["notify"] == 1
    assert harness2.services.effect_counts()["approvals"] == 1
    harness2.clock.advance(hours=1)
    harness2.service.dispatch_tick()
    recovered = harness2.db.fetch_one(
        "SELECT * FROM approval_requests WHERE approval_id=?", (request2["approval_id"],)
    )
    assert recovered["status"] == "sent"
    assert harness2.services.approvals.method_counts()["notify"] == 1
    assert harness2.services.effect_counts()["approvals"] == 1


def _world_app(settings, clock, world):
    services = WorldServices(clock=clock)
    app = create_app(settings, clock=clock, services=services, model=ScriptedModel())
    return app, services


def test_raising_delivery_is_retried_on_redelivery_and_sends_once(
    tmp_path, constants, fake_world, seed_prospect, monkeypatch
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
        follow_up_delay_hours=1,
        weekly_report_interval_days=30,
    )
    settings.ensure_dirs()
    app, _services = _world_app(settings, clock, world)
    frontdoor = app.state.frontdoor
    seed_prospect(app.state.service, enqueue=False)
    started = frontdoor.start_session(
        run_id="run-1",
        client_name="Acme Pilot",
        brief="Book qualified calls for the Forge pilot without discounting.",
        goal={"text": "Book qualified calls", "measure": "qualified calls"},
        world={
            "mcp_url": world.url,
            "operator_token": world.token,
            "expires_at": (constants.start + timedelta(days=2)).isoformat(),
        },
        virtual_now=constants.start.isoformat(),
    )
    assert started["accepted"] is True

    original_ingest = app.state.service.ingest_event
    calls = {"count": 0}

    def flaky_ingest(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("temporary handler failure")
        return original_ingest(*args, **kwargs)

    monkeypatch.setattr(app.state.service, "ingest_event", flaky_ingest)
    payload = {
        "type": "reply",
        "contact_id": "synthetic-contact",
        "email": "synthetic-contact@market.example",
        "prospect_id": "synthetic-team",
        "subject": "Pilot question",
        "text": "Can you tell me more about the scope?",
        "received_at": constants.start.isoformat(),
        "metadata": {"product_id": "forge"},
    }
    first = frontdoor.deliver(
        event_id="evt-raising-delivery",
        kind="mail.received",
        virtual_now=constants.start.isoformat(),
        payload=payload,
    )
    assert first["status"] == "deferred"
    event_row = app.state.db.fetch_one(
        "SELECT status FROM simhours_delivered_events WHERE event_id='evt-raising-delivery'"
    )
    assert event_row["status"] != "done"
    assert world.state.calls_for("send_mail") == []

    second = frontdoor.deliver(
        event_id="evt-raising-delivery",
        kind="mail.received",
        virtual_now=constants.start.isoformat(),
        payload=payload,
    )
    assert second["status"] == "handled"
    final_event = app.state.db.fetch_one(
        "SELECT status FROM simhours_delivered_events WHERE event_id='evt-raising-delivery'"
    )
    assert final_event["status"] == "done"
    assert len(world.state.calls_for("send_mail")) == 1
    receipts = [
        dict(r)
        for r in app.state.db.fetch_all(
            "SELECT r.receipt_id, r.action_id, o.action_type FROM receipts r "
            "JOIN outbox_actions o ON o.action_id=r.action_id ORDER BY r.rowid"
        )
    ]
    assert [r for r in receipts if r["action_type"] == "reply"] != []
    assert len([r for r in receipts if r["action_type"] == "reply"]) == 1
    assert app.state.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1
    assert app.state.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='reply'"
    )["c"] == 1
