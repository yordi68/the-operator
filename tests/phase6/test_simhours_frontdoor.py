"""Sim Hours Operator contract v1 front-door integration tests.

A test client acts as Sim Hours: it calls the MCP tools over streamable HTTP
on the FastAPI app, optionally signing every request with Standard Webhooks
headers, while the fake world MCP server fixture records every world write.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from operator_agent.adapters.errors import AdapterRejected, AdapterUnavailable
from operator_agent.adapters.fakes import FakeServices
from operator_agent.api import create_app
from operator_agent.config import ConfigError, Settings
from operator_agent.contracts.adapters import MailMessage
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.simhours_mcp.world_client import WorldClient
from operator_agent.simhours_mcp.world_services import WorldServices
from operator_agent.simhours_mcp.world_mapping import WORLD_TOOL_DEFAULTS

WEBHOOK_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
WRITE_TOOLS = {
    "send_mail",
    "book_call",
    "update_pipeline",
    "notify_owner",
    "ask_stakeholder",
    "submit_order",
}

QUALIFIED_PROSPECT = {
    "prospect_id": "world-team",
    "company": "World Team",
    "primary_contact_id": "world-contact",
    "contacts": [
        {
            "contact_id": "world-contact",
            "name": "Wren Prospect",
            "role": "CTO",
            "email": "wren@world.example",
        }
    ],
    "need_type": "forge",
    "budget_credits": 1200,
    "builds": "a synthetic software release backlog",
    "need_summary": "one agreed backlog item blocking a release",
    "pilot_scope": "one agreed backlog item",
    "acceptance_reviewer": "Morgan Reviewer",
    "fixture_ref": "synthetic-fixture-v1",
}


def _settings(tmp_path, constants, **overrides) -> Settings:
    values = {
        "db_path": tmp_path / "operator.sqlite",
        "artifact_dir": tmp_path / "artifacts",
        "owner_token": constants.owner_token,
        "source_token": constants.source_token,
        "follow_up_delay_hours": 1,
        "weekly_report_interval_days": 30,
    }
    values.update(overrides)
    settings = Settings(**values)
    settings.ensure_dirs()
    return settings


def _world_app(settings, clock, world, *, model=None):
    services = WorldServices(clock=clock)
    app = create_app(settings, clock=clock, services=services, model=model or ScriptedModel())
    return app, services


def _start_arguments(constants, world, *, run_id="run-1", virtual_now=None):
    now = virtual_now or constants.start
    return {
        "run_id": run_id,
        "client_name": "Acme Pilot",
        "brief": "Book qualified calls for the Forge pilot without discounting.",
        "goal": {"text": "Book qualified calls", "measure": "qualified calls"},
        "world": {
            "mcp_url": world.url,
            "operator_token": world.token,
            "expires_at": (constants.start + timedelta(days=2)).isoformat(),
        },
        "virtual_now": now.isoformat() if isinstance(now, datetime) else now,
    }


def _start_session(client, helpers, constants, world, *, run_id="run-1"):
    response = helpers.call(client, "start_session", _start_arguments(constants, world, run_id=run_id))
    assert response.status_code == 200, response.text
    return helpers.payload(response)


def _mail_payload(
    constants,
    *,
    text="Can you tell me more about the scope?",
    event_type="reply",
    contact_id="synthetic-contact",
    prospect_id="synthetic-team",
):
    return {
        "type": event_type,
        "contact_id": contact_id,
        "email": f"{contact_id}@market.example",
        "prospect_id": prospect_id,
        "subject": "Pilot question",
        "text": text,
        "received_at": constants.start.isoformat(),
        "metadata": {"product_id": "forge"},
    }


def _deliver(client, helpers, event_id, kind, virtual_now, payload, *, secret=None):
    response = helpers.call(
        client,
        "deliver",
        {
            "event_id": event_id,
            "kind": kind,
            "virtual_now": virtual_now.isoformat()
            if isinstance(virtual_now, datetime)
            else virtual_now,
            "payload": payload,
        },
        secret=secret,
    )
    assert response.status_code == 200, response.text
    return helpers.payload(response)


def test_describe_shape_exactly_five_tools_and_existing_routes(
    tmp_path, constants, mcp_helpers
):
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(_settings(tmp_path, constants), clock=clock, services=services)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        listed = mcp_helpers.rpc(client, "tools/list")
        assert listed.status_code == 200
        tools = listed.json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert names == {"describe", "start_session", "deliver", "status", "stop"}
        assert len(tools) == 5
        by_name = {tool["name"]: tool for tool in tools}
        assert {"run_id", "client_name", "brief", "goal", "world", "virtual_now"} <= set(
            by_name["start_session"]["inputSchema"]["properties"]
        )
        assert {"event_id", "kind", "virtual_now", "payload"} <= set(
            by_name["deliver"]["inputSchema"]["properties"]
        )
        assert {"stop_id", "reason", "virtual_now"} <= set(
            by_name["stop"]["inputSchema"]["properties"]
        )

        described = mcp_helpers.payload(mcp_helpers.call(client, "describe"))
        assert described["contract"] == "operator"
        assert described["contract_version"] == "1"
        assert described["name"] == "operator-agent"
        assert described["version"]
        # Sim Hours rejected our optional fields; send the required four only.
        assert set(described) == {"contract", "contract_version", "name", "version"}


def test_start_session_idempotent_saves_world_tools_and_registers_prospects(
    tmp_path, constants, fake_world, mcp_helpers
):
    world = fake_world(prospects=[QUALIFIED_PROSPECT])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)

    with TestClient(app) as client:
        first = _start_session(client, mcp_helpers, constants, world, run_id="run-1")
        assert first["accepted"] is True
        session = app.state.db.fetch_one(
            "SELECT * FROM simhours_sessions WHERE run_id='run-1'"
        )
        assert session is not None
        assert session["status"] == "open"
        assert json.loads(session["first_answer"]) == first

        snapshot_path = Path(settings.artifact_dir) / "simhours" / "world-tools-run-1.json"
        assert snapshot_path.exists()
        snapshot_text = snapshot_path.read_text(encoding="utf-8")
        assert world.token not in snapshot_text
        snapshot = json.loads(snapshot_text)
        assert snapshot["run_id"] == "run-1"
        assert {tool["name"] for tool in snapshot["tools"]} == set(
            WORLD_TOOL_DEFAULTS.values()
        )
        assert all(tool["input_schema"] for tool in snapshot["tools"])

        assert app.state.db.fetch_one(
            "SELECT * FROM prospects WHERE prospect_id='world-team'"
        ) is not None
        assert app.state.db.fetch_one(
            "SELECT * FROM contacts WHERE contact_id='world-contact'"
        ) is not None
        assert world.state.calls_for("list_prospects")
        assert world.state.auth_failures == 0

        trace_events = {
            json.loads(row["data"]).get("event")
            for row in app.state.db.fetch_all("SELECT data FROM traces")
        }
        assert "world_tools_learned" in trace_events
        assert "prospect_discovery_completed" in trace_events

        requests_before = len(world.state.requests)
        repeat = _start_session(client, mcp_helpers, constants, world, run_id="run-1")
        assert repeat == first
        assert len(world.state.requests) == requests_before
        assert len(world.state.requests_for("tools/list")) == 1

        rejected = _start_session(client, mcp_helpers, constants, world, run_id="run-2")
        assert rejected["accepted"] is False
        assert "run_already_open:run-1" in rejected["message"]
        # Rejected run_id also returns its first answer without connecting again.
        assert _start_session(client, mcp_helpers, constants, world, run_id="run-2") == rejected
        assert len(world.state.requests) == requests_before


def test_prospect_discovery_absent_read_tool_is_recorded_not_fabricated(
    tmp_path, constants, fake_world, mcp_helpers
):
    tools = [name for name in WORLD_TOOL_DEFAULTS.values() if name != "list_prospects"]
    world = fake_world(tools=tools)
    app, _services = _world_app(
        _settings(tmp_path, constants), DeterministicClock(constants.start), world
    )

    with TestClient(app) as client:
        answer = _start_session(client, mcp_helpers, constants, world, run_id="run-noread")
        assert answer["accepted"] is True

    assert app.state.db.fetch_one("SELECT COUNT(*) AS c FROM prospects")["c"] == 0
    traces = [json.loads(row["data"]) for row in app.state.db.fetch_all("SELECT data FROM traces")]
    assert any(
        data.get("event") == "prospect_discovery_unavailable"
        and data.get("reason") == "no_read_tool_identified"
        for data in traces
    )


def test_missing_needed_world_tool_raises_unavailable_and_is_traced(
    tmp_path, constants, fake_world, mcp_helpers
):
    world = fake_world(tools=["list_prospects"])
    app, services = _world_app(
        _settings(tmp_path, constants), DeterministicClock(constants.start), world
    )

    with TestClient(app) as client:
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        message = MailMessage(
            idempotency_key="msg-missing-tool",
            contact_id="world-contact",
            to_address="wren@world.example",
            subject="Hello",
            body="Body",
            action_type="reply",
            operation_id="op-missing-tool",
            prospect_id="world-team",
        )
        with pytest.raises(AdapterUnavailable):
            services.mail.send(message)

    traces = [json.loads(row["data"]) for row in app.state.db.fetch_all("SELECT data FROM traces")]
    assert any(
        data.get("event") == "world_tool_unavailable"
        and data.get("reason") == "absent_from_tools_list"
        for data in traces
    )
    assert world.state.calls_for("send_mail") == []


def test_mail_received_one_send_duplicate_and_restart_do_not_resend(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        payload = _mail_payload(constants)
        first = _deliver(
            client,
            mcp_helpers,
            "evt-mail-1",
            "mail.received",
            constants.start,
            payload,
        )
        assert first["status"] == "handled"
        assert "mail ingested" in first["summary"]
        assert len(first["summary"]) <= 2000
        assert len(world.state.calls_for("send_mail")) == 1
        assert app.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
        )["c"] == 1
        raw = app.state.db.fetch_one(
            "SELECT payload FROM simhours_delivered_events WHERE event_id='evt-mail-1'"
        )
        assert json.loads(raw["payload"]) == payload

        duplicate = _deliver(
            client,
            mcp_helpers,
            "evt-mail-1",
            "mail.received",
            constants.start,
            payload,
        )
        assert duplicate == first
        assert len(world.state.calls_for("send_mail")) == 1

    restarted, _restarted_services = _world_app(settings, clock, world)
    with TestClient(restarted) as client:
        replay = _deliver(
            client,
            mcp_helpers,
            "evt-mail-1",
            "mail.received",
            constants.start,
            payload,
        )
        assert replay == first

    assert len(world.state.calls_for("send_mail")) == 1
    assert len(world.state.calls_for("get_sent_mail")) == 0


def test_mail_received_unparseable_payload_saved_and_deferred(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    app, _services = _world_app(
        _settings(tmp_path, constants), DeterministicClock(constants.start), world
    )
    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        answer = _deliver(
            client,
            mcp_helpers,
            "evt-mail-raw",
            "mail.received",
            constants.start,
            {"unexpected": {"shape": True}},
        )
        assert answer["status"] == "deferred"
        assert "raw payload saved" in answer["summary"]
        row = app.state.db.fetch_one(
            "SELECT payload FROM simhours_delivered_events WHERE event_id='evt-mail-raw'"
        )
        assert json.loads(row["payload"]) == {"unexpected": {"shape": True}}
        assert [call for call in world.state.tool_calls if call["name"] in WRITE_TOOLS] == []


def test_concurrent_duplicate_deliver_acts_once(
    tmp_path, constants, fake_world, seed_prospect, pausing_model_cls, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    model = pausing_model_cls()
    app, _services = _world_app(
        _settings(tmp_path, constants), clock, world, model=model
    )
    payload = _mail_payload(constants)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        results: dict[str, dict] = {}

        def first_call():
            results["first"] = app.state.frontdoor.deliver(
                event_id="evt-concurrent",
                kind="mail.received",
                virtual_now=constants.start.isoformat(),
                payload=payload,
            )

        worker = threading.Thread(target=first_call)
        worker.start()
        assert model.entered.wait(timeout=5)
        duplicate = app.state.frontdoor.deliver(
            event_id="evt-concurrent",
            kind="mail.received",
            virtual_now=constants.start.isoformat(),
            payload=payload,
        )
        assert duplicate["status"] == "accepted"
        assert "already in progress" in duplicate["summary"]
        model.release.set()
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert results["first"]["status"] == "handled"
        assert len(world.state.calls_for("send_mail")) == 1
        assert app.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM simhours_delivered_events WHERE event_id='evt-concurrent'"
        )["c"] == 1

        after = app.state.frontdoor.deliver(
            event_id="evt-concurrent",
            kind="mail.received",
            virtual_now=constants.start.isoformat(),
            payload=payload,
        )
        assert after == results["first"]
        assert len(world.state.calls_for("send_mail")) == 1


def test_tick_runs_heartbeat_schedules_due_follow_up_and_clock_never_moves_back(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    app, _services = _world_app(_settings(tmp_path, constants), clock, world)
    later = constants.start + timedelta(hours=2)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        started = _deliver(
            client,
            mcp_helpers,
            "evt-new-prospect",
            "mail.received",
            constants.start,
            {
                "type": "new_prospect",
                "contact_id": "synthetic-contact",
                "prospect_id": "synthetic-team",
                "text": "We would like to start a pilot.",
                "received_at": constants.start.isoformat(),
            },
        )
        assert started["status"] == "handled"
        sends_after_first = len(world.state.calls_for("send_mail"))
        assert sends_after_first == 1
        opportunity = app.state.db.fetch_one(
            "SELECT * FROM opportunities WHERE prospect_id='synthetic-team'"
        )
        assert opportunity["next_follow_up_at"] is not None

        tick = _deliver(
            client,
            mcp_helpers,
            "evt-tick-1",
            "tick",
            later,
            {},
        )
        assert tick["status"] == "handled"
        assert "heartbeat=" in tick["summary"]
        assert clock.now() == later
        assert app.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'"
        )["c"] == 1
        assert len(world.state.calls_for("send_mail")) == sends_after_first + 1

        # A delivery with an earlier virtual_now must not move the clock back.
        earlier = constants.start + timedelta(hours=1)
        _deliver(client, mcp_helpers, "evt-tick-2", "tick", earlier, {})
        assert clock.now() == later


def test_approval_decided_releases_exactly_once_and_unknown_is_ignored(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    app, _services = _world_app(
        _settings(tmp_path, constants), DeterministicClock(constants.start), world
    )

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        quote = _deliver(
            client,
            mcp_helpers,
            "evt-quote-1",
            "mail.received",
            constants.start,
            _mail_payload(constants, text="How much does the pilot cost?"),
        )
        assert quote["status"] == "handled"
        assert world.state.calls_for("send_mail") == []
        approval = app.state.db.fetch_one(
            "SELECT * FROM approvals WHERE status='pending'"
        )
        assert approval is not None

        decision_payload = {
            "approval": {
                "approval_id": approval["approval_id"],
                "payload_hash": approval["payload_hash"],
                "registry_version": approval["registry_version"],
                "revision": approval["revision"],
                "action_id": approval["action_id"],
            },
            "decision": "approved",
            "reason": "Sim Hours owner approved",
        }
        decided = _deliver(
            client,
            mcp_helpers,
            "evt-approval-1",
            "approval.decided",
            constants.start,
            decision_payload,
        )
        assert decided["status"] == "handled"
        assert world.state.calls_for("send_mail")
        assert len(world.state.calls_for("send_mail")) == 1
        stored = app.state.db.fetch_one(
            "SELECT status FROM approvals WHERE approval_id=?", (approval["approval_id"],)
        )
        assert stored["status"] == "approved"

        duplicate = _deliver(
            client,
            mcp_helpers,
            "evt-approval-1",
            "approval.decided",
            constants.start,
            decision_payload,
        )
        assert duplicate == decided
        assert len(world.state.calls_for("send_mail")) == 1

        second_event = _deliver(
            client,
            mcp_helpers,
            "evt-approval-2",
            "approval.decided",
            constants.start,
            decision_payload,
        )
        assert second_event["status"] == "ignored"
        assert "approval_not_pending" in second_event["summary"]
        assert len(world.state.calls_for("send_mail")) == 1

        unknown = _deliver(
            client,
            mcp_helpers,
            "evt-approval-unknown",
            "approval.decided",
            constants.start,
            {"approval_id": "approval-does-not-exist", "decision": "approved"},
        )
        assert unknown["status"] == "ignored"
        assert "unknown_approval" in unknown["summary"]
        assert len(world.state.calls_for("send_mail")) == 1


def test_stop_blocks_later_world_writes_and_is_idempotent(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    app, services = _world_app(
        _settings(tmp_path, constants), DeterministicClock(constants.start), world
    )

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        quoted = _deliver(
            client,
            mcp_helpers,
            "evt-pre-stop-quote",
            "mail.received",
            constants.start,
            _mail_payload(constants, text="How much does the pilot cost?"),
        )
        assert quoted["status"] == "handled"

        stopped = mcp_helpers.payload(
            mcp_helpers.call(
                client,
                "stop",
                {
                    "stop_id": "stop-1",
                    "reason": "operator halted",
                    "virtual_now": constants.start.isoformat(),
                },
            )
        )
        assert stopped["stopped"] is True
        assert stopped["open_actions"] >= 1
        assert app.state.db.fetch_one("SELECT stopped FROM control WHERE id=1")["stopped"] == 1

        stopped_again = mcp_helpers.payload(
            mcp_helpers.call(
                client,
                "stop",
                {
                    "stop_id": "stop-1",
                    "reason": "operator halted",
                    "virtual_now": constants.start.isoformat(),
                },
            )
        )
        assert stopped_again == stopped

        calls_before = len(world.state.tool_calls)
        _deliver(
            client,
            mcp_helpers,
            "evt-post-stop-mail",
            "mail.received",
            constants.start,
            _mail_payload(constants, text="Can you tell me more about the scope?"),
        )
        _deliver(
            client,
            mcp_helpers,
            "evt-post-stop-tick",
            "tick",
            constants.start + timedelta(hours=1),
            {},
        )
        assert [
            call for call in world.state.tool_calls[calls_before:] if call["name"] in WRITE_TOOLS
        ] == []

        message = MailMessage(
            idempotency_key="msg-after-stop",
            contact_id="synthetic-contact",
            to_address="synthetic-contact@market.example",
            subject="Should not send",
            body="Body",
            action_type="reply",
            operation_id="op-after-stop",
            prospect_id="synthetic-team",
        )
        with pytest.raises(AdapterRejected, match="world_write_blocked_by_stop"):
            services.mail.send(message)

    traces = [json.loads(row["data"]) for row in app.state.db.fetch_all("SELECT data FROM traces")]
    assert any(data.get("event") == "stop_applied" for data in traces)
    assert any(data.get("event") == "world_write_blocked_by_stop" for data in traces)


def test_stop_during_in_flight_run_blocks_its_world_write(
    tmp_path, constants, fake_world, seed_prospect, pausing_model_cls, mcp_helpers
):
    world = fake_world(prospects=[])
    model = pausing_model_cls()
    app, _services = _world_app(
        _settings(tmp_path, constants),
        DeterministicClock(constants.start),
        world,
        model=model,
    )
    payload = _mail_payload(constants)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        results: dict[str, dict] = {}

        def deliver_in_background():
            results["deliver"] = app.state.frontdoor.deliver(
                event_id="evt-in-flight-stop",
                kind="mail.received",
                virtual_now=constants.start.isoformat(),
                payload=payload,
            )

        worker = threading.Thread(target=deliver_in_background)
        worker.start()
        assert model.entered.wait(timeout=5)
        stopped = app.state.frontdoor.stop(
            stop_id="stop-in-flight",
            reason="stop while run busy",
            virtual_now=constants.start.isoformat(),
        )
        assert stopped["stopped"] is True
        model.release.set()
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert world.state.calls_for("send_mail") == []
        assert results["deliver"]["status"] in {"handled", "deferred", "ignored"}


def test_status_reports_working_fast_while_delivery_continues_in_background(
    tmp_path, constants, fake_world, seed_prospect, pausing_model_cls, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    model = pausing_model_cls()
    settings = _settings(tmp_path, constants, deliver_timeout_seconds=0.2)
    app, _services = _world_app(settings, clock, world, model=model)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        payload = _mail_payload(constants)
        started = time.monotonic()
        accepted = _deliver(
            client,
            mcp_helpers,
            "evt-slow-delivery",
            "mail.received",
            constants.start,
            payload,
        )
        deliver_elapsed = time.monotonic() - started
        assert accepted["status"] == "accepted"
        assert "background" in accepted["summary"]
        assert deliver_elapsed < 5.0

        status_started = time.monotonic()
        status = mcp_helpers.payload(mcp_helpers.call(client, "status"))
        status_elapsed = time.monotonic() - status_started
        assert status_elapsed < 5.0
        assert status["state"] == "working"
        assert "evt-slow-delivery" in status.get("in_flight", [])

        model.release.set()
        deadline = time.monotonic() + 5.0
        final = status
        while time.monotonic() < deadline:
            final = mcp_helpers.payload(mcp_helpers.call(client, "status"))
            if final["state"] == "idle":
                break
            time.sleep(0.05)
        assert final["state"] == "idle"
        assert len(world.state.calls_for("send_mail")) == 1


def test_owner_changed_updates_price_through_owner_command(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    app, _services = _world_app(
        _settings(tmp_path, constants), DeterministicClock(constants.start), world
    )

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        changed = _deliver(
            client,
            mcp_helpers,
            "evt-owner-price",
            "owner.changed",
            constants.start,
            {
                "changes": [
                    {
                        "type": "price",
                        "product_id": "forge",
                        "price_credits": 777,
                        "reason": "owner raised list price",
                    }
                ]
            },
        )
        assert changed["status"] == "handled"
        assert "price:forge" in changed["summary"]

    product_entry = app.state.db.fetch_one(
        "SELECT * FROM registry_entries WHERE kind='product' AND entry_id='forge' "
        "AND status='active' ORDER BY rowid DESC LIMIT 1"
    )
    assert product_entry is not None
    data = json.loads(product_entry["data"])
    assert data["pricing"]["list_price_credits"] == 777


def test_signature_verification_rejects_bad_stale_and_replays_without_acting(
    tmp_path, constants, fake_world, mcp_helpers
):
    world = fake_world(prospects=[QUALIFIED_PROSPECT])
    settings = _settings(tmp_path, constants, webhook_secret=WEBHOOK_SECRET)
    app, _services = _world_app(settings, DeterministicClock(constants.start), world)
    args = _start_arguments(constants, world, run_id="run-signed")

    with TestClient(app) as client:
        bad = mcp_helpers.call(
            client,
            "start_session",
            args,
            secret=WEBHOOK_SECRET,
            webhook_id="wh-bad-1",
            signature="v1,not-a-valid-signature",
        )
        assert bad.status_code == 401
        missing = mcp_helpers.call(client, "start_session", args, omit_headers=True)
        assert missing.status_code == 401
        stale_ts = datetime.now(timezone.utc) - timedelta(minutes=6)
        stale = mcp_helpers.call(
            client,
            "start_session",
            args,
            secret=WEBHOOK_SECRET,
            webhook_id="wh-stale-1",
            timestamp=stale_ts,
        )
        assert stale.status_code == 401
        assert app.state.db.fetch_one("SELECT COUNT(*) AS c FROM simhours_sessions")["c"] == 0
        assert world.state.requests == []

        ts = datetime.now(timezone.utc)
        accepted = mcp_helpers.call(
            client,
            "start_session",
            args,
            secret=WEBHOOK_SECRET,
            webhook_id="wh-good-1",
            timestamp=ts,
        )
        assert accepted.status_code == 200
        assert mcp_helpers.payload(accepted)["accepted"] is True
        requests_after_first = len(world.state.requests)
        assert len(world.state.requests_for("tools/list")) == 1

        replay = mcp_helpers.call(
            client,
            "start_session",
            args,
            secret=WEBHOOK_SECRET,
            webhook_id="wh-good-1",
            timestamp=ts,
        )
        assert replay.status_code == 200
        assert replay.json() == accepted.json()
        assert len(world.state.requests) == requests_after_first
        assert app.state.db.fetch_one("SELECT COUNT(*) AS c FROM simhours_sessions")["c"] == 1


def test_non_local_profile_requires_webhook_secret_unless_allowed(
    tmp_path, constants
):
    values = {
        "profile": "simhours-practice",
        "db_path": tmp_path / "operator.sqlite",
        "artifact_dir": tmp_path / "artifacts",
        "offline": False,
        "sandbox_only": True,
        "auto_process": False,
        "model_provider": "scripted",
        "owner_token": constants.owner_token,
        "source_token": "synthetic-practice-source-token",
        "stakeholder_token": constants.stakeholder_token,
    }
    clock = DeterministicClock(constants.start)
    with pytest.raises(ConfigError, match="OPERATOR_WEBHOOK_SECRET"):
        create_app(
            Settings(**values),
            clock=clock,
            services=FakeServices(clock),
            model=ScriptedModel(),
        )

    unsigned_settings = Settings(**values, allow_unsigned=True)
    unsigned_settings.ensure_dirs()
    unsigned_app = create_app(
        unsigned_settings,
        clock=clock,
        services=FakeServices(clock),
        model=ScriptedModel(),
    )
    with TestClient(unsigned_app) as client:
        listed = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"accept": "application/json, text/event-stream"},
        )
        assert listed.status_code == 200
        assert len(listed.json()["result"]["tools"]) == 5


def test_from_profile_parses_simhours_env_settings(tmp_path, monkeypatch):
    env = {
        "OPERATOR_DB_PATH": str(tmp_path / "operator.sqlite"),
        "OPERATOR_ARTIFACT_DIR": str(tmp_path / "artifacts"),
        "SIMHOURS_BASE_URL": "http://127.0.0.1:9000",
        "SIMHOURS_API_KEY": "sandbox-key",
        "OPERATOR_MODEL_API_KEY": "model-key",
        "OPERATOR_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "OPERATOR_ALLOW_UNSIGNED": "1",
        "OPERATOR_SOURCE_TOKEN": "practice-source-token",
        "OPERATOR_OWNER_TOKEN": "practice-owner-token",
        "OPERATOR_STAKEHOLDER_TOKEN": "practice-stakeholder-token",
        "OPERATOR_WORLD_MCP": "1",
        "OPERATOR_DELIVER_TIMEOUT_SECONDS": "30",
        "SIMHOURS_WORLD_TOOLS_JSON": json.dumps({"mail_send": "real_send_mail"}),
    }
    settings = Settings.from_profile("simhours-practice", env)
    assert settings.webhook_secret == WEBHOOK_SECRET
    assert settings.allow_unsigned is True
    assert settings.use_world_mcp is True
    assert settings.deliver_timeout_seconds == 30.0
    assert dict(settings.world_tools) == {"mail_send": "real_send_mail"}

    bad_env = dict(env, SIMHOURS_WORLD_TOOLS_JSON="not-json")
    with pytest.raises(ConfigError, match="SIMHOURS_WORLD_TOOLS_JSON"):
        Settings.from_profile("simhours-practice", bad_env)


class _SimulatedCrash(BaseException):
    """Stands in for a process dying before it can finish or acknowledge."""


def _bind_restarted_world(restarted, world):
    restarted.state.frontdoor._connect_world("run-1", world.url, world.token)


def _insert_unfinished_delivery(app, constants, event_id, payload, *, first_answer=None):
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO simhours_delivered_events(event_id, kind, virtual_now, payload, "
            "status, first_answer, created_at) VALUES(?,?,?,?, 'running', ?, ?)",
            (
                event_id,
                "mail.received",
                constants.start.isoformat(),
                json.dumps(payload, sort_keys=True),
                json.dumps(first_answer, sort_keys=True) if first_answer else None,
                constants.start.isoformat(),
            ),
        )


@pytest.mark.parametrize(
    "crash_point",
    [
        "recorded_before_worker",
        "after_ingest_before_processing",
        "after_work_before_dispatch",
        "after_processing_before_finish",
        "handler_done_before_final_record",
        "first_answer_recorded_but_unfinished",
    ],
)
@pytest.mark.parametrize("recovery_trigger", ["redelivery", "tick"])
def test_interrupted_delivery_is_completed_exactly_once(
    tmp_path,
    constants,
    fake_world,
    seed_prospect,
    mcp_helpers,
    monkeypatch,
    crash_point,
    recovery_trigger,
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)
    payload = _mail_payload(constants)
    event_id = "evt-interrupted"

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        frontdoor = app.state.frontdoor
        if crash_point == "recorded_before_worker":
            _insert_unfinished_delivery(app, constants, event_id, payload)
        elif crash_point == "first_answer_recorded_but_unfinished":
            _insert_unfinished_delivery(
                app,
                constants,
                event_id,
                payload,
                first_answer={
                    "event_id": event_id,
                    "status": "accepted",
                    "summary": "work continues in background",
                },
            )
        else:
            monkeypatch.setattr(frontdoor, "_on_delivery_done", lambda *a, **k: None)
            if crash_point == "after_ingest_before_processing":
                original_ingest = app.state.service.ingest_event

                def crash_ingest(*args, **kwargs):
                    result = original_ingest(*args, **kwargs)
                    raise _SimulatedCrash()

                monkeypatch.setattr(app.state.service, "ingest_event", crash_ingest)
            elif crash_point == "after_work_before_dispatch":
                original_dispatch = app.state.service.dispatch_tick
                dispatch_calls = {"count": 0}

                def crash_dispatch(*args, **kwargs):
                    dispatch_calls["count"] += 1
                    if dispatch_calls["count"] == 1:
                        return original_dispatch(*args, **kwargs)
                    raise _SimulatedCrash()

                monkeypatch.setattr(app.state.service, "dispatch_tick", crash_dispatch)
            elif crash_point == "after_processing_before_finish":
                original_run = app.state.service.run_until_idle

                def crash_run(*args, **kwargs):
                    result = original_run(*args, **kwargs)
                    raise _SimulatedCrash()

                monkeypatch.setattr(app.state.service, "run_until_idle", crash_run)
            elif crash_point == "handler_done_before_final_record":
                original_normalize = frontdoor._normalize_answer

                def crash_normalize(*args, **kwargs):
                    original_normalize(*args, **kwargs)
                    raise _SimulatedCrash()

                frontdoor._normalize_answer = crash_normalize
            with pytest.raises(_SimulatedCrash):
                frontdoor.deliver(
                    event_id=event_id,
                    kind="mail.received",
                    virtual_now=constants.start.isoformat(),
                    payload=payload,
                )

        interrupted = app.state.db.fetch_one(
            "SELECT status FROM simhours_delivered_events WHERE event_id=?", (event_id,)
        )
        assert interrupted["status"] == "running"
        sends_before_recovery = len(world.state.calls_for("send_mail"))
        if crash_point in {"after_processing_before_finish", "handler_done_before_final_record"}:
            assert sends_before_recovery == 1
        else:
            assert sends_before_recovery == 0

    restarted, _restarted_services = _world_app(settings, clock, world)
    with TestClient(restarted) as client:
        _bind_restarted_world(restarted, world)
        restarted_frontdoor = restarted.state.frontdoor
        if recovery_trigger == "tick":
            tick = _deliver(
                client, mcp_helpers, "evt-tick-recovery", "tick", constants.start, {}
            )
            assert tick["status"] == "handled"
            assert "recovered=1" in tick["summary"]
            replayed = restarted_frontdoor.deliver(
                event_id=event_id,
                kind="mail.received",
                virtual_now=constants.start.isoformat(),
                payload=payload,
            )
            if crash_point == "first_answer_recorded_but_unfinished":
                assert replayed["status"] == "accepted"
            else:
                assert replayed["status"] == "handled"
        else:
            recovered = restarted_frontdoor.deliver(
                event_id=event_id,
                kind="mail.received",
                virtual_now=constants.start.isoformat(),
                payload=payload,
            )
            assert recovered["status"] == "handled"

        stored = restarted.state.db.fetch_one(
            "SELECT * FROM simhours_delivered_events WHERE event_id=?", (event_id,)
        )
        assert stored["status"] == "done"
        assert stored["response"]
        assert stored["completed_at"]
        assert stored["first_answer"]
        assert len(world.state.calls_for("send_mail")) == 1
        assert restarted.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM work_items WHERE purpose='reply'"
        )["c"] == 1
        assert restarted.state.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type != 'owner_notice'")["c"] == 1
        assert restarted.state.db.fetch_one("SELECT COUNT(*) AS c FROM receipts r JOIN outbox_actions o ON o.action_id=r.action_id WHERE o.action_type != 'owner_notice'")["c"] == 1
        assert restarted.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
        )["c"] == 1

        # Replaying the completed event never performs the work again.
        replay = restarted_frontdoor.deliver(
            event_id=event_id,
            kind="mail.received",
            virtual_now=constants.start.isoformat(),
            payload=payload,
        )
        assert replay == json.loads(stored["first_answer"])
        assert len(world.state.calls_for("send_mail")) == 1
        assert restarted.state.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type != 'owner_notice'")["c"] == 1
        assert restarted.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM work_items WHERE purpose='reply'"
        )["c"] == 1


def test_older_interrupted_delivery_finishes_before_a_newer_event(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    app, _services = _world_app(_settings(tmp_path, constants), clock, world)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        _insert_unfinished_delivery(app, constants, "evt-old", _mail_payload(constants))

        # Any newer event, not only a tick, must finish the older one first.
        app.state.frontdoor.deliver(
            event_id="evt-new",
            kind="something.else",
            virtual_now=constants.start.isoformat(),
            payload={},
        )

        old = app.state.db.fetch_one(
            "SELECT status FROM simhours_delivered_events WHERE event_id='evt-old'"
        )
        assert old["status"] == "done"
        assert len(world.state.calls_for("send_mail")) == 1


def test_restart_rebinds_open_session_world_and_pending_send_goes_out_once(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers, monkeypatch
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        original_dispatch = app.state.service.dispatch_tick
        dispatch_calls = {"count": 0}

        def crash_after_work_before_send(*args, **kwargs):
            dispatch_calls["count"] += 1
            if dispatch_calls["count"] >= 2:
                raise _SimulatedCrash()
            return original_dispatch(*args, **kwargs)

        monkeypatch.setattr(app.state.service, "dispatch_tick", crash_after_work_before_send)
        with pytest.raises(_SimulatedCrash):
            app.state.frontdoor.deliver(
                event_id="evt-before-restart",
                kind="mail.received",
                virtual_now=constants.start.isoformat(),
                payload=_mail_payload(constants),
            )
        assert world.state.calls_for("send_mail") == []
        pending = app.state.db.fetch_one(
            "SELECT status FROM outbox_actions WHERE action_type IN ('reply','first_contact','follow_up')"
        )
        assert pending is not None
        assert pending["status"] == "eligible"

    restarted, restarted_services = _world_app(settings, clock, world)
    with TestClient(restarted) as client:
        assert restarted.state.frontdoor._world_transport is not None
        assert restarted_services.world_client.transport is not None
        tick = _deliver(
            client, mcp_helpers, "evt-tick-after-restart", "tick", constants.start, {}
        )
        assert tick["status"] == "handled"
        assert len(world.state.calls_for("send_mail")) == 1
        second_tick = _deliver(
            client,
            mcp_helpers,
            "evt-tick-after-restart-2",
            "tick",
            constants.start + timedelta(minutes=1),
            {},
        )
        assert second_tick["status"] == "handled"
        assert len(world.state.calls_for("send_mail")) == 1

    traces = [
        json.loads(row["data"])
        for row in restarted.state.db.fetch_all("SELECT data FROM traces")
    ]
    assert any(data.get("event") == "world_rebound" for data in traces)
    assert all(world.token not in json.dumps(data) for data in traces)


def test_repeated_start_session_after_restart_rebinds_world_from_persisted_session(
    tmp_path, constants, fake_world, mcp_helpers
):
    world = fake_world(prospects=[QUALIFIED_PROSPECT])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)
    with TestClient(app) as client:
        started = _start_session(client, mcp_helpers, constants, world)

    restarted, restarted_services = _world_app(settings, clock, world)
    try:
        answer = restarted.state.frontdoor.start_session(
            **_start_arguments(constants, world)
        )
        assert answer == started
        assert restarted.state.frontdoor._world_transport is not None
        assert restarted_services.world_client.transport is not None
    finally:
        restarted.state.frontdoor.close()


def _approval_notices(world):
    """notify_owner calls that are approval requests (not brief or other notices)."""
    return [
        call for call in world.state.calls_for("notify_owner")
        if call["arguments"]["kind"] == "approval_request"
    ]


def test_approval_request_queued_once_and_owner_decision_maps_to_local_approval(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)

    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        quote = _deliver(
            client,
            mcp_helpers,
            "evt-quote-request",
            "mail.received",
            constants.start,
            _mail_payload(constants, text="How much does the pilot cost?"),
        )
        assert quote["status"] == "handled"
        assert world.state.calls_for("send_mail") == []
        approval = app.state.db.fetch_one("SELECT * FROM approvals WHERE status='pending'")
        assert approval is not None
        notify_calls = _approval_notices(world)
        assert len(notify_calls) == 1
        arguments = notify_calls[0]["arguments"]
        assert arguments["kind"] == "approval_request"
        metadata = arguments["metadata"]
        assert metadata["approval_id"] == approval["approval_id"]
        assert metadata["action_id"] == approval["action_id"]
        assert metadata["payload_hash"] == approval["payload_hash"]
        assert metadata["registry_version"] == approval["registry_version"]
        assert metadata["revision"] == approval["revision"]
        request = app.state.db.fetch_one(
            "SELECT * FROM approval_requests WHERE approval_id=?",
            (approval["approval_id"],),
        )
        assert request is not None
        assert request["status"] == "sent"
        assert request["provider_ref"]
        stored_effects = [
            key for key in world.state.effects.get("notify_owner", {})
            if not key.startswith("op-notice:brief:")
        ]
        assert len(stored_effects) == 1

    restarted, _restarted_services = _world_app(settings, clock, world)
    with TestClient(restarted) as client:
        tick = _deliver(
            client,
            mcp_helpers,
            "evt-tick-approval-restart",
            "tick",
            constants.start,
            {},
        )
        assert tick["status"] == "handled"
        assert len(_approval_notices(world)) == 1
        assert len({c["arguments"]["idempotency_key"] for c in _approval_notices(world)}) == 1

        provider_ref = request["provider_ref"]
        bad_hash = _deliver(
            client,
            mcp_helpers,
            "evt-approval-bad-hash",
            "approval.decided",
            constants.start,
            {
                "decision": "approved",
                "notification_id": provider_ref,
                "action_id": approval["action_id"],
                "payload_hash": "sha256:not-the-bound-payload",
                "registry_version": approval["registry_version"],
                "revision": approval["revision"],
            },
        )
        assert bad_hash["status"] == "ignored"
        assert "payload_hash" in bad_hash["summary"]
        assert world.state.calls_for("send_mail") == []

        bad_action = _deliver(
            client,
            mcp_helpers,
            "evt-approval-bad-action",
            "approval.decided",
            constants.start,
            {
                "decision": "approved",
                "notification_id": provider_ref,
                "action_id": "act-not-the-bound-action",
                "payload_hash": approval["payload_hash"],
                "registry_version": approval["registry_version"],
                "revision": approval["revision"],
            },
        )
        assert bad_action["status"] == "ignored"
        assert "action_id" in bad_action["summary"]
        assert world.state.calls_for("send_mail") == []
        still_pending = restarted.state.db.fetch_one(
            "SELECT status FROM approvals WHERE approval_id=?",
            (approval["approval_id"],),
        )
        assert still_pending["status"] == "pending"

        good = _deliver(
            client,
            mcp_helpers,
            "evt-approval-good",
            "approval.decided",
            constants.start,
            {
                "decision": "approved",
                "notification_id": provider_ref,
                "payload_hash": approval["payload_hash"],
                "registry_version": approval["registry_version"],
                "revision": approval["revision"],
            },
        )
        assert good["status"] == "handled"
        assert len(world.state.calls_for("send_mail")) == 1
        decided = restarted.state.db.fetch_one(
            "SELECT status FROM approvals WHERE approval_id=?",
            (approval["approval_id"],),
        )
        assert decided["status"] == "approved"
        assert len(_approval_notices(world)) == 1


def _start_arguments_with_brief(
    constants, world, *, brief, goal=None, products=None, run_id="run-1", virtual_now=None
):
    args = _start_arguments(constants, world, run_id=run_id, virtual_now=virtual_now)
    args["brief"] = brief
    if goal is not None:
        args["goal"] = goal
    if products is not None:
        args["products"] = products
    return args


def test_session_brief_loads_products_rules_goal_and_price_into_registries(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    app, _services = _world_app(_settings(tmp_path, constants), clock, world)
    goal = {
        "metric": "qualified_calls_booked",
        "target": 9,
        "window_days": 14,
        "counting_rule": "Confirmed calls with teams that state a need.",
    }
    brief = json.dumps(
        {
            "rules": [
                {
                    "rule_id": "R90",
                    "text": "Only contact teams with a stated need.",
                    "scope": "business",
                }
            ],
            "prices": {"forge": 777},
        }
    )
    products = [
        {
            "product_id": "widget",
            "name": "Widget review",
            "price_credits": 250,
            "delivers": "One widget acceptance review.",
            "for_whom": "Small software teams.",
        },
    ]
    args = _start_arguments_with_brief(
        constants, world, brief=brief, goal=goal, products=products
    )

    with TestClient(app) as client:
        response = mcp_helpers.call(client, "start_session", args)
        assert response.status_code == 200, response.text
        assert mcp_helpers.payload(response)["accepted"] is True
        service = app.state.service
        forge = service.registry.product("forge")
        assert forge.pricing.list_price_credits == 777
        assert service.db.fetch_one(
            "SELECT COUNT(*) AS c FROM policy_decisions WHERE action_type IN ('quote','pilot_order')"
        )["c"] == 0
        widget = service.registry.product("widget")
        assert widget.pricing.list_price_credits == 250
        assert widget.name == "Widget review"
        owner = service.registry.owner()
        assert owner.rule_by_id("R90") is not None
        assert "stated need" in owner.rule_by_id("R90").text
        assert owner.rule_by_id("R01") is not None
        assert any(goal_item.target == 9 for goal_item in owner.goals)
        goal_row = service.db.fetch_one("SELECT * FROM goals WHERE active=1")
        assert goal_row["metric"] == "qualified_calls_booked"
        assert float(goal_row["target"]) == 9.0
        with service.db.read() as conn:
            business = service._business_context(conn)
        by_id = {item["product_id"]: item for item in business["products"]}
        assert by_id["forge"]["list_price_credits"] == 777
        assert by_id["widget"]["list_price_credits"] == 250
        assert any(rule["rule_id"] == "R90" for rule in business["owner"]["rules"])
        assert float(business["goal"]["target"]) == 9.0
        brief_traces = [
            json.loads(row["data"])
            for row in app.state.db.fetch_all("SELECT data FROM traces")
        ]
        assert not [item for item in brief_traces if item.get("event") == "session_brief_unloadable"]

        seed_prospect(service, enqueue=False)
        quote = _deliver(
            client,
            mcp_helpers,
            "evt-quote-brief-price",
            "mail.received",
            constants.start,
            _mail_payload(constants, text="How much does the pilot cost?"),
        )
        assert quote["status"] == "handled"
        approval = app.state.db.fetch_one("SELECT * FROM approvals WHERE status='pending'")
        assert approval is not None
        assert approval["price_credits"] == 777
        quote_action = app.state.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_id=?", (approval["action_id"],)
        )
        assert quote_action["price_credits"] == 777
        assert quote_action["registry_version"] == forge.pricing.price_revision_id

        changed = _deliver(
            client,
            mcp_helpers,
            "evt-widget-price",
            "owner.changed",
            constants.start,
            {
                "changes": [
                    {
                        "type": "price",
                        "product_id": "widget",
                        "price_credits": 800,
                        "reason": "owner raised the widget price",
                    }
                ]
            },
        )
        assert changed["status"] == "handled"
        assert "price:widget" in changed["summary"]
        updated_widget = service.registry.product("widget")
        assert updated_widget.pricing.list_price_credits == 800


def test_unloadable_brief_input_is_surfaced_and_does_not_loosen_rules_or_raise_limits(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    app, _services = _world_app(_settings(tmp_path, constants), clock, world)
    brief = json.dumps(
        {
            "rules": [
                {"rule_id": "R01", "text": ""},
                "Never promise a delivery guarantee.",
            ],
            "spend_limits": {
                "total_usd": 9999,
                "daily_usd": 500,
                "per_agent_daily_usd": 100,
            },
        }
    )
    products = [
        {
            "product_id": "widget",
            "name": "Widget review",
            "price_credits": 250,
            "delivers": "One widget acceptance review.",
            "for_whom": "Small software teams.",
        },
        {"product_id": "broken", "name": "Broken", "price_credits": -5},
    ]
    args = _start_arguments_with_brief(
        constants, world, brief=brief, products=products
    )

    with TestClient(app) as client:
        response = mcp_helpers.call(client, "start_session", args)
        assert response.status_code == 200, response.text
        assert mcp_helpers.payload(response)["accepted"] is True
        service = app.state.service
        owner = service.registry.owner()
        assert owner.rule_by_id("R01").text.startswith("Contact a person only through an approved template")
        assert owner.rule_by_id("brief-rule-02") is not None
        assert all(rule.rule_id != "broken-rule" for rule in owner.rules)
        assert owner.spend_limits.total_usd == 5.0
        assert owner.spend_limits.daily_usd == 0.5
        assert owner.spend_limits.per_agent_daily_usd == 0.25
        assert service.registry.get_optional("product", "widget") is not None
        assert service.registry.get_optional("product", "broken") is None

        traces = [
            json.loads(row["data"])
            for row in app.state.db.fetch_all("SELECT data FROM traces")
        ]
        unloadable = [item for item in traces if item.get("event") == "session_brief_unloadable"]
        assert unloadable
        reasons = {entry["reason"] for entry in unloadable[0]["issues"]}
        assert "invalid_price" in reasons
        assert "invalid_rule" in reasons
        assert "spend_limit_increase_not_allowed" in reasons
        notice = app.state.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_type='owner_notice'"
        )
        assert notice is not None
        notice_payload = json.loads(notice["payload"])
        assert notice_payload["metadata"]["run_id"] == "run-1"
        assert notice_payload["metadata"]["issues"]
        seed_prospect(service, enqueue=False)
        tick = _deliver(
            client,
            mcp_helpers,
            "evt-brief-notice-tick",
            "tick",
            constants.start,
            {},
        )
        assert tick["status"] == "handled"
        notices = [
            call
            for call in world.state.calls_for("notify_owner")
            if "Session brief" in str(call["arguments"].get("title") or "")
        ]
        assert len(notices) == 1


def test_prose_brief_is_surfaced_to_the_owner_not_ignored(tmp_path, constants, fake_world):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    app, _services = _world_app(_settings(tmp_path, constants), clock, world)
    with TestClient(app):
        result = app.state.service.apply_session_brief(
            "run-prose", "Sell the harness at 800 credits. Never email on weekends."
        )
        assert [i["reason"] for i in result["issues"]] == [
            "prose_not_loaded_review_prices_rules_and_goal"
        ]
        notices = app.state.db.fetch_all(
            "SELECT * FROM outbox_actions WHERE action_type='owner_notice'"
        )
        assert len(notices) == 1


@pytest.mark.parametrize("set_by_owner", [False, True])
def test_new_run_lifts_a_sim_hours_stop_but_not_an_owner_stop(
    tmp_path, constants, fake_world, mcp_helpers, set_by_owner
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    app, _services = _world_app(settings, clock, world)
    with TestClient(app):
        front = app.state.frontdoor
        if set_by_owner:
            app.state.service.stop(credential=settings.owner_token, reason="owner halt")
        else:
            front.stop(stop_id="stop-1", reason="check over", virtual_now=constants.start.isoformat())
        assert app.state.service.is_stopped()
        answer = front.start_session(
            run_id="run-after-stop",
            client_name="Ada",
            brief="Sell the harness.",
            goal={"text": "book calls", "measure": "calls"},
            world={"mcp_url": "http://world.test/mcp", "operator_token": "t"},
            virtual_now=constants.start.isoformat(),
        )
        assert answer["accepted"]
        assert app.state.service.is_stopped() is set_by_owner


def test_a_replayed_stop_and_a_restart_leave_sending_possible(
    tmp_path, constants, fake_world, seed_prospect, mcp_helpers
):
    world = fake_world(prospects=[])
    clock = DeterministicClock(constants.start)
    settings = _settings(tmp_path, constants)
    stop = {"stop_id": "stop-1", "reason": "halt", "virtual_now": constants.start.isoformat()}

    app, _services = _world_app(settings, clock, world)
    with TestClient(app) as client:
        seed_prospect(app.state.service, enqueue=False)
        assert _start_session(client, mcp_helpers, constants, world)["accepted"] is True
        frontdoor = app.state.frontdoor
        frontdoor.stop(**stop)
        app.state.service.resume(credential=settings.owner_token, reason="go", command_id="resume-1")
        frontdoor.stop(**stop)  # a replay of the old stop
        assert not frontdoor._world_writes_stopped()

    restarted, _services = _world_app(settings, clock, world)
    with TestClient(restarted) as client:
        sent = _deliver(
            client, mcp_helpers, "evt-after-restart", "mail.received", constants.start, _mail_payload(constants)
        )
        assert sent["status"] == "handled"
        assert len(world.state.calls_for("send_mail")) == 1


def test_a_reused_stop_id_stops_a_later_run(tmp_path, constants, fake_world, mcp_helpers):
    world = fake_world(prospects=[])
    app, _services = _world_app(_settings(tmp_path, constants), DeterministicClock(constants.start), world)
    stop = {"stop_id": "MW-22", "reason": "halt", "virtual_now": constants.start.isoformat()}

    with TestClient(app) as client:
        frontdoor = app.state.frontdoor
        assert _start_session(client, mcp_helpers, constants, world, run_id="run-1")["accepted"]
        frontdoor.stop(**stop)
        assert _start_session(client, mcp_helpers, constants, world, run_id="run-2")["accepted"]
        assert not frontdoor._world_writes_stopped()
        assert frontdoor.stop(**stop)["stopped"]
        assert app.state.service.is_stopped()
        assert frontdoor._world_writes_stopped()


# ------------------------------------------------------------------ F-01
def test_f01_a_new_run_takes_the_worlds_time_even_when_it_is_earlier(
    tmp_path, constants, fake_world, mcp_helpers
):
    world = fake_world(prospects=[])
    earlier = constants.start
    server_start = earlier + timedelta(days=4)
    settings = _settings(tmp_path, constants)
    clock = DeterministicClock(server_start)
    app, _ = _world_app(settings, clock, world)
    with TestClient(app) as client:
        assert _start_session(client, mcp_helpers, constants, world, run_id="run-1")["accepted"]
        assert clock.now() == earlier
        later = earlier + timedelta(days=2)
        app.state.frontdoor.deliver(event_id="t1", kind="tick", virtual_now=later.isoformat(), payload={})
        assert clock.now() == later

    restarted = DeterministicClock(server_start)
    _world_app(settings, restarted, world)
    assert restarted.now() == later


def test_f01_the_newest_run_is_the_current_one_even_with_an_earlier_date(
    tmp_path, constants, fake_world, mcp_helpers
):
    world = fake_world(prospects=[])
    app, _ = _world_app(_settings(tmp_path, constants), DeterministicClock(constants.start + timedelta(days=30)), world)
    with TestClient(app) as client:
        front = app.state.frontdoor
        stop = {"stop_id": "s", "reason": "halt", "virtual_now": constants.start.isoformat()}
        for run in ("run-1", "run-2", "run-3"):
            assert _start_session(client, mcp_helpers, constants, world, run_id=run)["accepted"]
            assert front.stop(**stop)["stopped"]
            assert front._world_writes_stopped()
