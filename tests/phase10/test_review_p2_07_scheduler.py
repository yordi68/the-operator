"""P2-07: serve runs heartbeat/startup recovery itself and the market clock persists."""
from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from operator_agent.adapters.fakes import FakeServices
from operator_agent.api import create_app
from operator_agent.config import Settings
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import iso

START = "2026-12-23T12:00:00+00:00"


def _practice_settings(tmp_path, *, scheduler_enabled=True, interval=30.0) -> Settings:
    settings = Settings(
        profile="simhours-practice",
        offline=True,
        sandbox_only=True,
        auto_process=False,
        model_provider="scripted",
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token="synthetic-owner-token",
        source_token="synthetic-source-token",
        stakeholder_token="synthetic-stakeholder-token",
        follow_up_delay_hours=1,
        weekly_report_interval_days=30,
        scheduler_enabled=scheduler_enabled,
        heartbeat_interval_seconds=interval,
    )
    settings.ensure_dirs()
    return settings


def _insert_open_session(app, *, run_id="run-1", virtual_now=START):
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO simhours_sessions(run_id, client_name, brief, goal, world_url, world_token, "
            "virtual_now, status, first_answer, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                "Acme Pilot",
                "Book qualified calls",
                "{}",
                "",
                "",
                virtual_now,
                "open",
                '{"accepted": true}',
                virtual_now,
            ),
        )


def _make_due_follow_up(app, seed_prospect):
    seed_prospect(app.state.service)
    due = iso(app.state.service.clock.now() - timedelta(minutes=5))
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE opportunities SET next_follow_up_at=?, stage='contacted' "
            "WHERE prospect_id='synthetic-team'",
            (due,),
        )


def test_serve_lifespan_runs_heartbeat_and_startup_recovery_without_a_tick(
    tmp_path, seed_prospect
):
    clock = DeterministicClock(START)
    services = FakeServices(clock)
    settings = _practice_settings(tmp_path)
    app = create_app(settings, clock=clock, services=services, model=ScriptedModel())
    _make_due_follow_up(app, seed_prospect)
    _insert_open_session(app)
    before_clock = clock.now()

    with TestClient(app):
        # Startup recovery ran the heartbeat, scheduled the due follow-up and
        # processed/dispatched it without any Sim Hours tick.
        assert app.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'"
        )["c"] == 1
        assert app.state.db.fetch_one(
            "SELECT status FROM work_items WHERE purpose='follow_up'"
        )["status"] == "done"
        assert services.effect_counts()["mail"] == 1
        # The internal scheduler never advanced the market clock on its own.
        assert clock.now() == before_clock


def test_scheduler_does_not_act_without_a_session_or_while_stopped(
    tmp_path, seed_prospect, make_event
):
    clock = DeterministicClock(START)
    services = FakeServices(clock)
    settings = _practice_settings(tmp_path)
    app = create_app(settings, clock=clock, services=services, model=ScriptedModel())
    seed_prospect(app.state.service)
    # Queue real work but provide no open Sim Hours session.
    app.state.service.ingest_event(
        make_event(
            "scheduler-no-session",
            "reply",
            event_id="evt-scheduler-no-session",
            text="Can you tell me more about the scope?",
        ),
        settings.source_token,
    )
    with TestClient(app):
        skipped = app.state.scheduler.run_once()
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "no_session"
        assert services.effect_counts()["mail"] == 0
        assert app.state.model.calls == []

    # With a session but the kill switch set, the scheduler still does nothing.
    app2 = create_app(settings, clock=clock, services=services, model=ScriptedModel())
    _insert_open_session(app2, run_id="run-stopped")
    app2.state.service.stop(credential=settings.owner_token, reason="halt")
    with TestClient(app2):
        stopped = app2.state.scheduler.run_once()
        assert stopped["status"] == "skipped"
        assert stopped["reason"] == "stopped"
        assert services.effect_counts()["mail"] == 0


def test_restart_restores_persisted_market_clock_and_does_not_move_it_to_wall_time(
    tmp_path, constants
):
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
        stakeholder_token=constants.stakeholder_token,
        scheduler_enabled=False,
    )
    settings.ensure_dirs()
    clock_one = DeterministicClock(constants.start)
    app_one = create_app(
        settings,
        clock=clock_one,
        services=FakeServices(clock_one),
        model=ScriptedModel(),
    )
    later = constants.start + timedelta(hours=3)
    app_one.state.frontdoor.deliver(
        event_id="evt-clock-persist",
        kind="tick",
        virtual_now=later.isoformat(),
        payload={},
    )
    assert clock_one.now() == later

    clock_two = DeterministicClock(constants.start)
    app_two = create_app(
        settings,
        clock=clock_two,
        services=FakeServices(clock_two),
        model=ScriptedModel(),
    )
    assert clock_two.now() == later

    # A default wall-time WorldClock used in the simhours profiles is also
    # overridden by the persisted simulated time rather than jumping to now.
    from operator_agent.simhours_mcp.world_services import WorldClock

    world_clock = WorldClock()
    restored_at = clock_two.now()
    world_clock.restore(restored_at)
    assert world_clock.now() == restored_at
