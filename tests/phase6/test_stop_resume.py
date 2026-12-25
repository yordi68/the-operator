"""P0-09: stop blocks every world write and resume restores sending without a restart."""
from __future__ import annotations

from datetime import timedelta

import pytest

from operator_agent.adapters.errors import AdapterRejected
from operator_agent.api import create_app
from operator_agent.config import Settings
from operator_agent.contracts.adapters import MailMessage
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.simhours_mcp.world_services import WorldServices


def _start(client_app, constants, world):
    frontdoor = client_app.state.frontdoor
    answer = frontdoor.start_session(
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
    assert answer["accepted"] is True
    return frontdoor


def _reply_payload(constants, text="Can you tell me more about the scope?"):
    return {
        "type": "reply",
        "contact_id": "synthetic-contact",
        "email": "synthetic-contact@market.example",
        "prospect_id": "synthetic-team",
        "subject": "Pilot question",
        "text": text,
        "received_at": constants.start.isoformat(),
        "metadata": {"product_id": "forge"},
    }


def test_stop_blocks_writes_and_resume_restores_sending_without_restart(
    tmp_path, constants, fake_world, seed_prospect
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
    services = WorldServices(clock=clock)
    app = create_app(settings, clock=clock, services=services, model=ScriptedModel())
    frontdoor = app.state.frontdoor
    seed_prospect(app.state.service, enqueue=False)
    _start(app, constants, world)

    stopped = frontdoor.stop(
        stop_id="stop-resume-1",
        reason="operator halted",
        virtual_now=constants.start.isoformat(),
    )
    assert stopped["stopped"] is True
    assert app.state.db.fetch_one("SELECT stopped FROM control WHERE id=1")["stopped"] == 1
    assert services.world_client.write_blocked is True

    message = MailMessage(
        idempotency_key="msg-while-stopped",
        contact_id="synthetic-contact",
        to_address="synthetic-contact@market.example",
        subject="Should not send",
        body="Body",
        action_type="reply",
        operation_id="op-while-stopped",
        prospect_id="synthetic-team",
    )
    with pytest.raises(AdapterRejected, match="world_write_blocked_by_stop"):
        services.mail.send(message)
    assert world.state.calls_for("send_mail") == []

    resumed = app.state.service.resume(
        credential=settings.owner_token,
        reason="operator resumes",
        command_id="resume-1",
    )
    assert resumed["stopped"] is False
    assert app.state.db.fetch_one("SELECT stopped FROM control WHERE id=1")["stopped"] == 0

    # No restart: the already-bound world gate must clear on the next call.
    assert services.world_client.write_blocked is False
    assert frontdoor._world_stopped is False
    delivered = frontdoor.deliver(
        event_id="evt-after-resume",
        kind="mail.received",
        virtual_now=constants.start.isoformat(),
        payload=_reply_payload(constants),
    )
    assert delivered["status"] == "handled"
    assert len(world.state.calls_for("send_mail")) == 1
    effect = world.state.effects.get("send_mail") or {}
    assert len(effect) == 1
    assert app.state.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1

    # A second stop with the same audit id stays idempotent, then a new stop
    # blocks writes again and a second resume restores them without restart.
    stopped_again = frontdoor.stop(
        stop_id="stop-resume-2",
        reason="operator halted again",
        virtual_now=(constants.start + timedelta(minutes=5)).isoformat(),
    )
    assert stopped_again["stopped"] is True
    with pytest.raises(AdapterRejected, match="world_write_blocked_by_stop"):
        services.mail.send(message)
    resumed_again = app.state.service.resume(
        credential=settings.owner_token,
        reason="operator resumes again",
        command_id="resume-2",
    )
    assert resumed_again["stopped"] is False
    assert services.world_client.write_blocked is False
    assert frontdoor._world_stopped is False
    delivered_again = frontdoor.deliver(
        event_id="evt-after-resume-2",
        kind="mail.received",
        virtual_now=(constants.start + timedelta(minutes=6)).isoformat(),
        payload=_reply_payload(constants, text="What does the pilot include?"),
    )
    assert delivered_again["status"] == "handled"
    assert len(world.state.calls_for("send_mail")) == 2
