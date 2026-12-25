"""HTTP API contract tests on the supported FastAPI -> OperatorService path.

Mapped from the prototype ``/local/events`` payload (``event_type``,
``occurred_at``, nested ``payload``) to canonical ``LocalEventInput`` fields
(``type``, ``received_at``, flat prospect/contact/text/metadata) and from the
single-call prototype flow to a routine reply that routes directly to
Prospect Engagement for one scripted model invocation.
"""
import pytest
from fastapi.testclient import TestClient

from operator_agent.api import create_app
from operator_agent.config import Settings
from operator_agent.core.clock import DeterministicClock
from operator_agent.adapters.fakes import FakeServices


def _source_headers(constants):
    return {"Authorization": f"Bearer {constants.source_token}"}


def _settings(tmp_path, constants):
    return Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
    )


def test_local_service_health_ready_and_scripted_reply_event(tmp_path, constants, event_payload, seed_prospect):
    settings = _settings(tmp_path, constants)
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(settings, clock=clock, services=services)

    with TestClient(app) as client:
        health = client.get("/health")
        ready = client.get("/ready")
        seed_prospect(app.state.service)
        response = client.post(
            "/local/events",
            headers=_source_headers(constants),
            json=event_payload(
                external_event_id="synthetic-1",
                event_type="reply",
                text="Can you tell me more about the scope?",
            ),
        )

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "profile": "local"}
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "schema_version": 4}
    assert response.status_code == 202

    result = response.json()
    work_id = result["work_item_id"]
    assert result["status"] == "accepted"
    assert isinstance(work_id, str) and work_id
    assert result["event_id"].startswith("evt-")
    assert result["type"] == "reply"
    assert result["result"]["status"] == "accepted"
    assert result["result"]["work_item_id"] == work_id
    assert result["processing"] is not None

    assert len(app.state.model.calls) == 1
    model_call = app.state.model.calls[0]
    assert model_call["kind"] == "engagement.reply"
    assert model_call["agent_id"] == "prospect_engagement"
    assert model_call["work_item_id"] == work_id

    inbox = app.state.db.fetch_one(
        "SELECT * FROM inbox_events WHERE external_event_id=?", ("synthetic-1",)
    )
    assert inbox is not None
    assert inbox["source"] == "local_market"
    assert inbox["event_id"] == result["event_id"]
    assert inbox["type"] == "reply"
    assert inbox["status"] == "processed"

    work = app.state.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_id,))
    assert work is not None
    assert work["purpose"] == "reply"
    assert work["status"] == "done"

    proposal = app.state.db.fetch_one(
        "SELECT * FROM proposals WHERE work_item_id=? ORDER BY created_at, rowid LIMIT 1", (work_id,)
    )
    assert proposal is not None
    assert proposal["kind"] == "message"
    assert proposal["status"] == "committed"

    action = app.state.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE work_item_id=? AND action_type='reply'", (work_id,)
    )
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    receipts = app.state.db.fetch_all("SELECT * FROM receipts")
    assert len(receipts) == 1
    outbound = app.state.db.fetch_all("SELECT * FROM messages WHERE direction='outbound'")
    assert len(outbound) == 1
    assert services.effect_counts()["mail"] == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "sim_hours"},
        {"type": "made_up"},
        {"external_event_id": ""},
        {"received_at": "2026-12-23T12:00:00"},
        {"metadata": ["not", "an", "object"]},
    ],
    ids=[
        "adapter-supplied-source-field",
        "unknown-event-type",
        "empty-external-id",
        "naive-timestamp",
        "non-object-metadata",
    ],
)
def test_invalid_event_is_rejected_before_model_invocation_or_write(
    tmp_path, constants, event_payload, changes
):
    settings = _settings(tmp_path, constants)
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(settings, clock=clock, services=services)

    with TestClient(app) as client:
        response = client.post(
            "/local/events",
            headers=_source_headers(constants),
            json=event_payload() | changes,
        )

    assert response.status_code == 422
    assert app.state.model.calls == []
    assert all(count == 0 for count in services.effect_counts().values())
    for table in (
        "inbox_events",
        "work_items",
        "outbox_actions",
        "messages",
        "proposals",
        "outbox_actions",
        "traces",
    ):
        count = app.state.db.fetch_one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
        assert count == 0, table


@pytest.mark.parametrize("missing", ["external_event_id", "type", "received_at"])
def test_missing_required_ingress_field_cannot_reach_model_or_database(
    tmp_path, constants, event_payload, missing
):
    settings = _settings(tmp_path, constants)
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(settings, clock=clock, services=services)
    payload = event_payload()
    del payload[missing]

    with TestClient(app) as client:
        response = client.post(
            "/local/events",
            headers=_source_headers(constants),
            json=payload,
        )

    assert response.status_code == 422
    assert app.state.model.calls == []
    for table in ("inbox_events", "work_items", "outbox_actions", "messages", "traces"):
        count = app.state.db.fetch_one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
        assert count == 0, table


def test_unknown_runtime_profile_is_rejected():
    with pytest.raises(ValueError):
        Settings.from_profile("unknown")
