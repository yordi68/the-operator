"""Phase 1 ingress tests on the canonical HTTP -> OperatorService path.

Ported from the prototype ``SQLiteStore``/API ingress tests onto the canonical
``/local/events`` body, ``source, external_event_id`` dedup key and durable
opt-out suppression path.
"""
from fastapi.testclient import TestClient

from operator_agent.adapters.fakes import FakeServices
from operator_agent.api import create_app
from operator_agent.config import Settings
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import Database


def test_duplicate_delivery_after_restart_is_deduplicated_without_model_call_or_effect(
    tmp_path, constants, event_payload, seed_prospect, snapshot_business
):
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
    )
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    event = event_payload("prospect-001", "reply", text="Can you tell me more about scope?")

    first_app = create_app(settings, clock=clock, services=services, model=ScriptedModel())
    source_headers = {"Authorization": f"Bearer {constants.source_token}"}
    with TestClient(first_app) as client:
        seed_prospect(first_app.state.service)
        original = client.post("/local/events", headers=source_headers, json=event)

    assert original.status_code == 202
    first_body = original.json()
    assert first_body["status"] == "accepted"
    assert first_body["work_item_id"]
    assert len(first_app.state.model.calls) == 1
    assert services.effect_counts()["mail"] == 1
    action = Database(settings.db_path).fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='reply'"
    )
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    before = snapshot_business(Database(settings.db_path))

    restarted_clock = DeterministicClock(constants.start)
    restarted_services = FakeServices(restarted_clock)
    restarted_app = create_app(
        settings, clock=restarted_clock, services=restarted_services, model=ScriptedModel()
    )
    with TestClient(restarted_app) as client:
        duplicate = client.post("/local/events", headers=source_headers, json=event)

    assert duplicate.status_code == 202
    duplicate_body = duplicate.json()
    assert duplicate_body["status"] == "deduplicated"
    assert duplicate_body["event_id"] == first_body["event_id"]
    assert duplicate_body["work_item_id"] is None
    assert duplicate_body["result"]["inbox_row_created"] is False
    assert restarted_app.state.model.calls == []
    assert all(count == 0 for count in restarted_services.effect_counts().values())
    assert snapshot_business(Database(settings.db_path)) == before


def test_explicit_opt_out_is_durable_before_acceptance_and_skips_model(
    tmp_path, constants, event_payload, seed_prospect
):
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
    )
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(settings, clock=clock, services=services)
    source_headers = {"Authorization": f"Bearer {constants.source_token}"}

    with TestClient(app) as client:
        seed_prospect(app.state.service)
        response = client.post(
            "/local/events",
            headers=source_headers,
            json=event_payload("reply-opt-out", "opt_out", text="Stop contacting me"),
        )
        later = client.post(
            "/local/events",
            headers=source_headers,
            json=event_payload("later-unclassified", "reply", text="Actually tell me more?"),
        )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert body["work_item_id"] is None
    assert body["result"]["model_calls"] == 0
    assert app.state.model.calls == []
    reopened = Database(settings.db_path)
    assert reopened.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id=?", ("synthetic-contact",)
    )["consent"] == "opted_out"
    suppression = reopened.fetch_one(
        "SELECT * FROM contact_suppressions WHERE contact_id=? AND active=1",
        ("synthetic-contact",),
    )
    assert suppression is not None
    assert suppression["source_event_id"] == body["event_id"]
    assert later.status_code == 202
    assert later.json()["work_item_id"] is None
    assert app.state.model.calls == []
    assert reopened.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id=?", ("synthetic-contact",)
    )["consent"] == "opted_out"
    effects = services.effect_counts()
    assert effects["mail"] == 0
    assert effects["calendar"] == 0
    assert effects["delivery"] == 0
    assert effects["approvals"] == 0
    assert effects["stakeholders"] == 0
