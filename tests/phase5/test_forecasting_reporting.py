"""Phase 5 owner goal, forecast and plan reporting regressions."""
from __future__ import annotations

import json

import pytest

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


def test_forecast_evaluation_plan_and_weekly_report_reconcile_to_ledgers(
    make_harness, seed_prospect
):
    harness = make_harness(
        settings_overrides={"weekly_report_interval_days": 7, "follow_up_delay_hours": 30}
    )
    service = harness.service
    seed_prospect(service)
    baseline = service.record_forecast(
        subject="qualified_calls_booked:week1-4",
        predicted=6.0,
        assumptions="36 teams, standard response mix",
        plan_ref="initial-campaign",
    )
    assert baseline["status"] == "applied"
    assert baseline["forecast_id"].startswith("fc-")

    plan = _owner(
        service,
        "phase5-adjust-plan",
        "adjust_plan",
        plan_ref="week3-4",
        adjustment="Focus follow-up on teams with budget at active list price.",
        metric="qualified_calls_booked",
        target=7.0,
    )
    assert plan["status"] == "applied"

    evaluated = service.evaluate_forecast(baseline["forecast_id"], 4.0)
    assert evaluated["outcome"] == 4.0
    assert evaluated["error"] == -2.0

    harness.clock.advance(days=7)
    assert service.heartbeat_tick()["weekly_reports"] == 1
    service.run_until_idle()
    proposal = harness.db.fetch_one(
        "SELECT * FROM proposals WHERE kind='owner_report' ORDER BY rowid DESC LIMIT 1"
    )
    assert proposal is not None and proposal["status"] == "committed"
    payload = json.loads(proposal["payload"])
    report = payload["payload"]["report"]
    assert report["goal_metric"] == "qualified_calls_booked"
    assert report["goal_target"] == 6.0
    assert report["goal"]["qualified_calls"] == 0
    assert report["goal"]["progress_ratio"] == 0.0
    assert report["forecast_summary"]["evaluated_count"] == 1
    assert report["forecast_summary"]["mean_absolute_error"] == 2.0
    assert report["forecasts"][0]["forecast_id"] == baseline["forecast_id"]
    assert report["latest_plan"]["plan_ref"] == "week3-4"
    assert report["latest_plan"]["target"] == 7.0
    assert report["spend_usd"] >= 0
    assert "spend_by_agent_day" in report
    assert "handoffs_by_reason" in report
    assert "opt_out_count" in report
    assert report["summary"].startswith("0 qualified call(s)")

    goal_trace = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='goal' ORDER BY rowid"
        )
    ]
    assert any(item.get("event") == "forecast_recorded" for item in goal_trace)
    assert any(item.get("event") == "forecast_evaluated" for item in goal_trace)
    assert any(item.get("event") == "plan_adjusted" for item in goal_trace)


def test_forecast_errors_accumulate_and_unknown_forecast_is_rejected(make_harness):
    harness = make_harness()
    service = harness.service
    first = service.record_forecast(subject="calls", predicted=10.0, assumptions="a")
    second = service.record_forecast(subject="calls", predicted=8.0, assumptions="b")
    service.evaluate_forecast(first["forecast_id"], 7.0)
    service.evaluate_forecast(second["forecast_id"], 9.0)
    with harness.db.read() as conn:
        report = service._report_data(conn)
    assert report["forecast_summary"]["evaluated_count"] == 2
    # abs errors are 3 and 1 -> mean 2
    assert report["forecast_summary"]["mean_absolute_error"] == 2.0
    with pytest.raises(ValueError, match="unknown_forecast"):
        service.evaluate_forecast("missing-forecast", 1.0)
