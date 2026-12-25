"""P2-01: owner reports compare progress with the expected pace and state risk plainly."""
from __future__ import annotations

import json

from operator_agent.contracts import parse_owner_command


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


def _weekly_report(harness, service):
    assert service.heartbeat_tick()["weekly_reports"] == 1
    service.run_until_idle()
    proposal = harness.db.fetch_one(
        "SELECT * FROM proposals WHERE kind='owner_report' ORDER BY rowid DESC LIMIT 1"
    )
    assert proposal is not None and proposal["status"] == "committed"
    payload = json.loads(proposal["payload"])
    return payload, payload["payload"]["report"]


def test_weekly_report_behind_pace_states_risk_plainly(make_harness, seed_prospect):
    harness = make_harness(settings_overrides={"weekly_report_interval_days": 14})
    service = harness.service
    seed_prospect(service)
    harness.clock.advance(days=14)
    payload, report = _weekly_report(harness, service)

    goal = report["goal"]
    assert goal["days_elapsed"] == 14.0
    assert goal["days_total"] == 28.0
    # target 6 over 28 days: expected by day 14 is 3.0; observed is 0.
    assert goal["expected_progress"] == 3.0
    assert goal["pace_ratio"] == 0.0
    assert goal["at_risk"] is True
    assert goal["risk_level"] == "at_risk"
    assert report["risk_level"] == "at_risk"
    assert report["at_risk"] is True
    assert report["risk_statement"] == goal["risk_statement"]
    statement = report["risk_statement"].lower()
    assert "at risk" in statement
    assert "behind" in statement
    assert "expected" in statement
    assert "at risk" in report["summary"].lower()
    assert "expected" in report["summary"].lower()
    assert "at risk" in payload["free_text"].lower()


def test_weekly_report_ahead_of_pace_does_not_report_risk(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"weekly_report_interval_days": 14})
    service = harness.service
    seed_prospect(service)
    booking = service.ingest_event(
        make_event(
            "p2-01-book",
            "reply",
            event_id="evt-p2-01-book",
            text="Happy to talk, please book a call next week.",
        ),
        harness.settings.source_token,
    )
    assert booking["status"] == "accepted"
    service.run_until_idle()
    booked = _owner(
        service,
        "p2-01-goal",
        "set_goal",
        metric="qualified_calls_booked",
        target=1.0,
        window_days=28,
        counting_rule="confirmed calendar bookings with a qualified team",
    )
    assert booked["status"] == "applied"
    harness.clock.advance(days=14)
    payload, report = _weekly_report(harness, service)

    goal = report["goal"]
    assert goal["qualified_calls"] == 1
    # target 1 over 28 days: expected by day 14 is 0.5; observed is 1.0.
    assert goal["expected_progress"] == 0.5
    assert goal["pace_ratio"] == 2.0
    assert goal["at_risk"] is False
    assert goal["risk_level"] == "ahead"
    assert report["at_risk"] is False
    assert report["risk_level"] == "ahead"
    assert "at risk" not in report["risk_statement"].lower()
    assert "ahead" in report["risk_statement"].lower()
    assert "at risk" not in payload["free_text"].lower()
