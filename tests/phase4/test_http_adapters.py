"""Phase 4 real-transport HTTP adapter and contract fixture tests."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from operator_agent.adapters.errors import (
    AdapterRejected,
    AdapterUnavailable,
    AmbiguousEffectError,
    LookupIndeterminate,
)
from operator_agent.adapters.external import ExternalServices, build_external_services
from operator_agent.adapters.http_client import JsonHttpClient
from operator_agent.api import create_app
from operator_agent.config import ConfigError, Settings
from operator_agent.contracts import InboundEvent, InboundEventType, parse_owner_command
from operator_agent.contracts.adapters import (
    CalendarRequest,
    MailMessage,
    OrderRequest,
    OwnerNotification,
    PipelineUpdate,
    StakeholderQuestion,
)
from operator_agent.contracts.model import ModelTask
from operator_agent.model.approved import ApprovedChatModel, ModelProviderError
from operator_agent.model.scripted import ScriptedModel
from operator_agent.registries.store import next_version

TEST_KEY = "phase4-test-key"


def _settings(server, tmp_path, **overrides):
    values = {
        "profile": "simhours-sandbox",
        "db_path": tmp_path / "operator.sqlite",
        "artifact_dir": tmp_path / "artifacts",
        "offline": False,
        "sandbox_only": True,
        "auto_process": False,
        "model_provider": "approved",
        "model_name": "fixture-model",
        "simhours_base_url": server.base_url,
        "simhours_api_key": TEST_KEY,
        "forge_base_url": server.base_url,
        "forge_api_key": TEST_KEY,
        "owner_token": "owner-phase4",
        "source_token": "source-phase4",
        "stakeholder_token": "stakeholder-phase4",
        # Direct Settings external-profile tests predate the signed /mcp
        # front door; allow unsigned for their legacy REST service wiring.
        "allow_unsigned": True,
    }
    values.update(overrides)
    settings = Settings(**values)
    settings.ensure_dirs()
    return settings


def _approval_for(db, action_type):
    action = db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type=? ORDER BY rowid DESC LIMIT 1",
        (action_type,),
    )
    assert action is not None
    approval = db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'",
        (action["action_id"],),
    )
    assert approval is not None
    return action, approval


def _owner_command(service, command_id, command_type, **fields):
    payload = {
        "command_id": command_id,
        "type": command_type,
        "issued_at": service._now().isoformat(),
    }
    payload.update(fields)
    return service.submit_owner_command(
        parse_owner_command(payload), service.settings.owner_token
    )


def _mail_message(key="msg-1"):
    return MailMessage(
        idempotency_key=key,
        contact_id="contact-1",
        to_address="contact-1@example.test",
        subject="Scope",
        body="Hello",
        action_type="reply",
        operation_id=f"op-{key}",
        prospect_id="prospect-1",
        action_id="action-1",
    )


def test_real_http_adapters_cover_all_configured_surfaces_and_idempotency(
    contract_server, tmp_path
):
    server = contract_server
    settings = _settings(server, tmp_path)
    services = build_external_services(settings)
    try:
        services.sync_clock()
        assert services.clock.now().isoformat() == server.clock.now().isoformat()
        assert services.clock.synced is True

        server.state.events.append(
            {
                "event_id": "evt-http-1",
                "source": "untrusted-body-source",
                "external_event_id": "external-http-1",
                "type": "reply",
                "received_at": "2026-01-05T08:05:00+00:00",
                "prospect_id": "synthetic-team",
                "contact_id": "synthetic-contact",
                "text": "Can you tell me more about scope?",
                "metadata": {"product_id": "forge"},
                "schema_version": "1",
            }
        )
        events = services.events.list_events(limit=5)
        assert len(events) == 1
        assert events[0].source == "simhours_market"
        assert events[0].text == "Can you tell me more about scope?"
        assert services.events.ack_event("evt-http-1")["acknowledged"] is True
        assert server.state.acked_events == ["evt-http-1"]

        mail = _mail_message()
        sent = services.mail.send(mail)
        assert sent.provider_ref.startswith("mail-")
        assert sent.idempotency_key == mail.idempotency_key
        duplicate = services.mail.send(mail)
        assert duplicate.duplicate is True
        assert duplicate.provider_ref == sent.provider_ref
        assert len(server.state.mail) == 1
        found = services.mail.lookup(mail.idempotency_key)
        assert found is not None and found.provider_ref == sent.provider_ref
        assert services.mail.lookup("missing") is None

        calendar = CalendarRequest(
            idempotency_key="cal-1",
            contact_id="contact-1",
            prospect_id="prospect-1",
            slot=datetime(2026, 1, 6, 14, 0, tzinfo=timezone.utc),
        )
        booked = services.calendar.book(calendar)
        assert booked.provider_ref.startswith("cal-")
        assert services.calendar.book(calendar).provider_ref == booked.provider_ref
        assert services.calendar.lookup("cal-1").slot == calendar.slot
        assert services.calendar.lookup("missing-cal") is None

        update = PipelineUpdate(
            idempotency_key="pipe-1",
            opportunity_id="opp-1",
            stage="contacted",
            outcome="contacted",
            reason="first touch",
        )
        projected = services.pipeline.project(update)
        assert projected["provider_ref"].startswith("pipe-")
        assert services.pipeline.lookup("pipe-1")["stage"] == "contacted"
        assert services.pipeline.lookup("missing-pipe") is None

        notification = OwnerNotification(
            idempotency_key="notice-1",
            kind="act_and_tell",
            title="Notice",
            body="Owner notice body",
            action_id="action-1",
        )
        notified = services.approvals.notify(notification)
        assert notified["provider_ref"].startswith("notice-")
        assert services.approvals.lookup("notice-1")["title"] == "Notice"
        assert services.approvals.lookup("missing-notice") is None

        question = StakeholderQuestion(
            idempotency_key="q-1",
            stakeholder_id="theo_grant",
            topic="pilot_terms",
            question="What blocks fulfillment?",
            work_item_id="work-1",
        )
        asked = services.stakeholders.ask(question)
        assert asked["provider_ref"].startswith("question-")
        assert services.stakeholders.lookup("q-1")["topic"] == "pilot_terms"
        assert services.stakeholders.lookup("missing-q") is None

        # Every mutating HTTP call carried the idempotency header and auth.
        mutation_calls = [
            call
            for call in server.calls("POST")
            if call["path"]
            in {
                "/v1/mail/messages",
                "/v1/calendar/bookings",
                "/v1/pipeline/updates",
                "/v1/approvals/notifications",
                "/v1/stakeholders/questions",
            }
        ]
        assert len(mutation_calls) == 7
        assert all(call["authorization"] == f"Bearer {TEST_KEY}" for call in mutation_calls)
        assert all(call["idempotency_key"] for call in mutation_calls)
    finally:
        services.close()

    bad = build_external_services(
        _settings(server, tmp_path, simhours_api_key="wrong-key", forge_api_key="wrong-key")
    )
    try:
        with pytest.raises(AdapterRejected, match="provider_auth_failed"):
            bad.mail.lookup("msg-1")
    finally:
        bad.close()


def test_forge_and_simhours_market_delivery_routes_are_product_configurable(
    contract_server, tmp_path
):
    server = contract_server
    services = build_external_services(_settings(server, tmp_path))
    try:
        base = {
            "order_id": "FRG-ROUTE-001",
            "product_id": "forge",
            "product_name": "Forge pilot",
            "prospect_id": "prospect-1",
            "company": "Prospect Co",
            "contact_id": "contact-1",
            "scope": "one backlog item",
            "price_credits": 600,
            "terms_version": "V1",
            "acceptance_reviewer": "Reviewer",
            "fixture_ref": "fixture-v1",
            "delivery_channel": "forge_factory_v1",
            "created_at": datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc),
        }
        forge_request = OrderRequest(**base)
        forge_result = services.delivery.submit_order(forge_request)
        assert forge_result.order_id == "FRG-ROUTE-001"
        assert forge_result.status == "accepted"
        assert len(server.state.forge_orders) == 1
        duplicate = services.delivery.submit_order(forge_request)
        assert duplicate.duplicate is True
        assert len(server.state.forge_orders) == 1
        assert any(
            call["path"] == "/v1/factory/orders"
            and call["idempotency_key"] == "FRG-ROUTE-001"
            for call in server.calls("POST")
        )

        market_request = OrderRequest(
            **(
                base
                | {
                    "order_id": "MKT-ROUTE-001",
                    "product_id": "acceptance-review",
                    "delivery_channel": "simhours_market_v1",
                }
            )
        )
        market_result = services.delivery.submit_order(market_request)
        assert market_result.order_id == "MKT-ROUTE-001"
        assert len(server.state.market_orders) == 1
        assert not server.state.forge_orders.get("MKT-ROUTE-001")
        assert any(
            call["path"] == "/v1/market/orders" for call in server.calls("POST")
        )

        server.state.set_order_status(
            "forge_factory_v1", "FRG-ROUTE-001", "delivered"
        )
        status = services.delivery.order_status(
            "FRG-ROUTE-001", delivery_channel="forge_factory_v1"
        )
        assert status is not None and status.status == "delivered"
        market_status = services.delivery.order_status(
            "MKT-ROUTE-001", delivery_channel="simhours_market_v1"
        )
        assert market_status is not None and market_status.status == "accepted"
        assert (
            services.delivery.order_status(
                "FRG-ABSENT", delivery_channel="forge_factory_v1"
            )
            is None
        )

        wrong_channel = OrderRequest(
            **(base | {"order_id": "FRG-WRONG-CHANNEL", "delivery_channel": "unknown_channel"})
        )
        with pytest.raises(AdapterRejected, match="delivery_channel_unavailable"):
            services.delivery.submit_order(wrong_channel)
    finally:
        services.close()


def test_http_transport_classifies_ambiguous_and_lookup_failures():
    def timeout_transport(request):
        if request.method == "POST":
            raise httpx.ReadTimeout("response lost", request=request)
        if "absent-lookup" in str(request.url):
            return httpx.Response(404, json={"error": "not_found"}, request=request)
        raise httpx.ReadTimeout("lookup lost", request=request)

    client = JsonHttpClient(
        base_url="https://contract.invalid",
        api_key="test",
        timeout=0.5,
        transport=httpx.MockTransport(timeout_transport),
        paths={"mutate": "/v1/mutate", "lookup": "/v1/lookup/{idempotency_key}"},
    )
    with pytest.raises(AmbiguousEffectError):
        client.request("POST", client.path("mutate"), json_body={}, mode="mutation")
    with pytest.raises(LookupIndeterminate):
        client.request(
            "GET", client.path("lookup", idempotency_key="pending"), mode="lookup"
        )
    assert (
        client.request(
            "GET",
            client.path("lookup", idempotency_key="absent-lookup"),
            mode="lookup",
            allow_404=True,
        )
        is None
    )

    def connect_transport(request):
        raise httpx.ConnectError("refused", request=request)

    connect_client = JsonHttpClient(
        base_url="https://contract.invalid",
        api_key="test",
        transport=httpx.MockTransport(connect_transport),
        paths={"mutate": "/v1/mutate"},
    )
    with pytest.raises(AdapterUnavailable):
        connect_client.request(
            "POST", connect_client.path("mutate"), json_body={}, mode="mutation"
        )


def test_approved_model_http_adapter_returns_structured_output_and_usage(
    contract_server
):
    server = contract_server
    model = ApprovedChatModel(
        base_url=f"{server.base_url}/v1",
        api_key=TEST_KEY,
        model_name="fixture-model",
    )
    task = ModelTask(
        kind="engagement.reply",
        agent_id="prospect_engagement",
        model="fixture-model",
        instructions="Respond as the Operator.",
        sections=[{"name": "prospect", "text": "Synthetic prospect context"}],
        context={"work": {"purpose": "reply"}},
        task={"work_item_id": "work-1", "purpose": "reply"},
        max_output_tokens=321,
    )
    try:
        response = model.invoke(task)
    finally:
        model.close()
    assert response.output == server.state.chat_output
    assert response.model == "fixture-model"
    assert response.usage.input_tokens == 123
    assert response.usage.output_tokens == 45
    expected_cost = round(123 / 1000 * 0.0015 + 45 / 1000 * 0.0060, 6)
    assert response.usage.cost_usd == expected_cost
    request = server.calls("POST", "/v1/chat/completions")[-1]
    assert request["authorization"] == f"Bearer {TEST_KEY}"
    assert request["body"]["model"] == "fixture-model"
    assert request["body"]["max_tokens"] == 321
    assert request["body"]["response_format"] == {"type": "json_object"}

    server.state.next_status_code[("POST", "/v1/chat/completions")] = 503
    failing = ApprovedChatModel(
        base_url=f"{server.base_url}/v1",
        api_key=TEST_KEY,
        model_name="fixture-model",
        max_retries=0,
    )
    try:
        with pytest.raises(ModelProviderError, match="HTTP 503"):
            failing.invoke(task)
    finally:
        failing.close()


def test_approved_pilot_runs_through_http_adapters_receipt_status_and_restart(
    contract_server, tmp_path, make_harness, make_event, seed_prospect
):
    server = contract_server
    clock = server.clock
    settings = _settings(server, tmp_path)
    services = build_external_services(settings, clock=clock)
    harness = make_harness(
        settings=settings,
        clock=clock,
        services=services,
        model=ScriptedModel(),
    )
    service = harness.service
    seed_prospect(service)
    signed = service.ingest_event(
        make_event(
            "phase4-pilot",
            "reply",
            event_id="evt-phase4-pilot",
            text="We accept the pilot; the one agreed backlog item works for us.",
            metadata={},
        ),
        settings.source_token,
    )
    assert signed["status"] == "accepted"
    service.run_until_idle()
    order_action, approval = _approval_for(harness.db, "pilot_order")
    assert order_action["status"] == "pending_approval"
    assert not server.state.forge_orders
    approved = _owner_command(
        service,
        "phase4-approve-pilot",
        "approve_action",
        approval_id=approval["approval_id"],
        payload_hash=approval["payload_hash"],
        registry_version=approval["registry_version"],
    )
    assert approved["status"] == "applied"
    dispatched = service.dispatch_tick()
    assert dispatched["dispatched"] >= 1
    assert len(server.state.forge_orders) == 1
    order_id, server_order = next(iter(server.state.forge_orders.items()))
    assert server_order["request"]["delivery_channel"] == "forge_factory_v1"
    delivery = harness.db.fetch_one("SELECT * FROM delivery_orders")
    assert delivery["order_id"] == order_id
    assert delivery["status"] == "accepted"
    assert delivery["receipt_id"]
    order_receipt = harness.db.fetch_one(
        "SELECT * FROM receipts WHERE action_id=?", (order_action["action_id"],)
    )
    assert order_receipt is not None
    assert order_receipt["provider_ref"] == order_id
    service.run_until_idle()
    assert len(server.state.forge_orders) == 1

    # Delivery status change drives a receipt-backed customer update over mail.
    server.state.set_order_status("forge_factory_v1", order_id, "delivered")
    clock.advance(hours=25)
    tick = service.heartbeat_tick()
    assert tick["delivery_status_checks"] == 1
    assert tick["status_updates"] == 1
    assert service.run_until_idle()["processed"] >= 1
    delivery_after = harness.db.fetch_one("SELECT * FROM delivery_orders")
    assert delivery_after["status"] == "delivered"
    status_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='status_update' ORDER BY rowid DESC LIMIT 1"
    )
    assert status_action is not None
    assert status_action["status"] in {"sent", "reconciled"}
    assert status_action["receipt_id"]
    sent_mail_bodies = [
        call["body"].get("body", "")
        for call in server.calls("POST", "/v1/mail/messages")
    ]
    assert any(order_id in body and "delivered" in body for body in sent_mail_bodies)

    # Restart on the same SQLite volume keeps the single receipt/order and adds no effect.
    service.close()
    harness.db.close()
    restarted_services = build_external_services(settings, clock=clock)
    restarted = make_harness(
        settings=settings,
        clock=clock,
        services=restarted_services,
        model=ScriptedModel(),
    )
    try:
        assert restarted.service.dispatch_tick()["dispatched"] == 0
        assert restarted.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 1
        assert restarted.db.fetch_one("SELECT COUNT(*) AS c FROM receipts WHERE adapter='delivery'")["c"] == 1
        assert len(server.state.forge_orders) == 1
    finally:
        restarted.service.close()
        restarted.db.close()
        restarted_services.close()


def test_product_registry_delivery_channel_selects_market_adapter_config_only(
    contract_server, tmp_path, make_harness, make_event, seed_prospect
):
    server = contract_server
    clock = server.clock
    settings = _settings(server, tmp_path)
    services = build_external_services(settings, clock=clock)
    harness = make_harness(
        settings=settings,
        clock=clock,
        services=services,
        model=ScriptedModel(),
    )
    service = harness.service
    product = service.registry.product("acceptance-review")
    data = product.model_dump(mode="json")
    data["version"] = next_version(product.version, "minor")
    data["delivery_channel"]["adapter"] = "simhours_market_v1"
    service.registry.insert_entry("product", data, supersede=True)
    seed_prospect(
        service,
        prospect_id="review-team",
        contact_id="review-contact",
        company="Review Team",
        need_type="acceptance_review",
        budget_credits=500,
    )
    signed = service.ingest_event(
        make_event(
            "phase4-review-pilot",
            "reply",
            event_id="evt-phase4-review-pilot",
            prospect_id="review-team",
            contact_id="review-contact",
            text=(
                "We accept the pilot; the one agreed backlog item works for us. "
                "Acceptance reviewer: Review Lead. Fixture: synthetic-review-v1."
            ),
            metadata={
                "product_id": "acceptance-review",
                "acceptance_reviewer": "Review Lead",
                "fixture_ref": "synthetic-review-v1",
            },
        ),
        settings.source_token,
    )
    assert signed["status"] == "accepted"
    service.run_until_idle()
    order_action, approval = _approval_for(harness.db, "pilot_order")
    assert order_action["price_credits"] == 150
    assert json.loads(order_action["payload"])["product_id"] == "acceptance-review"
    approved = _owner_command(
        service,
        "phase4-approve-review",
        "approve_action",
        approval_id=approval["approval_id"],
        payload_hash=approval["payload_hash"],
        registry_version=approval["registry_version"],
    )
    assert approved["status"] == "applied"
    assert service.dispatch_tick()["dispatched"] >= 1
    assert len(server.state.market_orders) == 1
    assert not server.state.forge_orders
    order_id = next(iter(server.state.market_orders))
    assert order_id.startswith("RVW-")
    assert server.state.market_orders[order_id]["request"]["delivery_channel"] == "simhours_market_v1"
    delivery = harness.db.fetch_one("SELECT * FROM delivery_orders")
    assert delivery["order_id"] == order_id
    assert delivery["product_id"] == "acceptance-review"
    service.close()
    harness.db.close()
    services.close()


def test_contract_smoke_command_and_build_external_validation(
    contract_server, tmp_path, monkeypatch
):
    from operator_agent.cli import main
    from operator_agent.contract_smoke import run_contract_smoke

    server = contract_server
    settings = _settings(server, tmp_path)
    summary = run_contract_smoke(
        settings, output_path=tmp_path / "contract-smoke.json"
    )
    assert summary["passed"] is True
    assert summary["read_only"] is True
    assert all(
        item["status"] in {"passed", "optional_unsupported"}
        for item in summary["checks"]
    )
    checks = {item["check"]: item for item in summary["checks"]}
    assert checks["clock"]["status"] == "passed"
    assert checks["contract_info"]["status"] == "passed"
    assert checks["forge_order_status_confirmed_absent"]["detail"]["absent"] is True
    evidence = json.loads((tmp_path / "contract-smoke.json").read_text(encoding="utf-8"))
    assert evidence["passed"] is True
    assert TEST_KEY not in json.dumps(evidence)
    # Smoke command is read-only: no mutating contract calls were made.
    assert server.calls("POST") == []

    monkeypatch.setenv("SIMHOURS_BASE_URL", server.base_url)
    monkeypatch.setenv("SIMHOURS_API_KEY", TEST_KEY)
    monkeypatch.setenv("OPERATOR_MODEL_PROVIDER", "scripted")
    monkeypatch.setenv("OPERATOR_MODEL_API_KEY", "unused-model-key")
    monkeypatch.setenv("OPERATOR_SOURCE_TOKEN", "phase4-cli-source-token")
    monkeypatch.setenv("OPERATOR_OWNER_TOKEN", "phase4-cli-owner-token")
    monkeypatch.setenv("OPERATOR_STAKEHOLDER_TOKEN", "phase4-cli-stakeholder-token")
    artifact_dir = tmp_path / "cli-artifacts"
    main(
        [
            "contract-smoke",
            "--profile",
            "simhours-sandbox",
            "--artifact-dir",
            str(artifact_dir),
        ]
    )
    assert (artifact_dir / "contract-smoke.json").exists()

    with pytest.raises(ConfigError, match="SIMHOURS_BASE_URL"):
        build_external_services(
            Settings(
                profile="simhours-sandbox",
                offline=False,
                simhours_base_url=None,
                simhours_api_key="x",
                source_token="phase4-source-token",
                owner_token="phase4-owner-token",
                stakeholder_token="phase4-stakeholder-token",
            )
        )


def test_forge_lost_response_reconciles_through_http_order_status_without_duplicate(
    contract_server, tmp_path, make_harness, make_event, seed_prospect
):
    server = contract_server
    clock = server.clock
    settings = _settings(server, tmp_path)
    services = build_external_services(settings, clock=clock)
    harness = make_harness(
        settings=settings,
        clock=clock,
        services=services,
        model=ScriptedModel(),
    )
    try:
        service = harness.service
        seed_prospect(service)
        service.ingest_event(
            make_event(
                "phase4-crash-pilot",
                "reply",
                event_id="evt-phase4-crash-pilot",
                text="We accept the pilot; the one agreed backlog item works for us.",
                metadata={},
            ),
            settings.source_token,
        )
        service.run_until_idle()
        order_action, approval = _approval_for(harness.db, "pilot_order")
        approved = _owner_command(
            service,
            "phase4-approve-crash-pilot",
            "approve_action",
            approval_id=approval["approval_id"],
            payload_hash=approval["payload_hash"],
            registry_version=approval["registry_version"],
        )
        assert approved["status"] == "applied"
        server.state.fail_after_accept_once.add("/v1/factory/orders")
        first = service.dispatch_tick()
        assert first["ambiguous"] == 1
        assert len(server.state.forge_orders) == 1
        order_id = next(iter(server.state.forge_orders))
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts WHERE adapter='delivery'")["c"] == 0
        action_mid = harness.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
        )
        assert action_mid["status"] in {"attempted", "ambiguous"}
        assert action_mid["receipt_id"] is None

        reconciled = service.dispatch_tick()
        assert reconciled["reconciled"] == 1
        assert len(server.state.forge_orders) == 1
        assert len(server.state.market_orders) == 0
        order_posts = [
            call for call in server.calls("POST", "/v1/factory/orders")
        ]
        assert len(order_posts) == 1
        order_gets = [
            call
            for call in server.calls("GET", "/v1/factory/orders/")
            if call["path"].endswith(order_id)
        ]
        assert order_gets
        receipt = harness.db.fetch_one("SELECT * FROM receipts WHERE adapter='delivery'")
        assert receipt is not None
        assert receipt["action_id"] == order_action["action_id"]
        assert receipt["source"] == "lookup"
        assert receipt["provider_ref"] == order_id
        action_after = harness.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
        )
        assert action_after["status"] == "reconciled"
        assert action_after["receipt_id"] == receipt["receipt_id"]
        delivery = harness.db.fetch_one("SELECT * FROM delivery_orders")
        assert delivery["order_id"] == order_id
        assert delivery["receipt_id"] == receipt["receipt_id"]
        # Repeated reconciliation creates no second receipt or delivery order.
        service.dispatch_tick()
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts WHERE adapter='delivery'")["c"] == 1
        assert len(server.state.forge_orders) == 1
    finally:
        harness.service.close()
        harness.db.close()
        services.close()


def test_external_profile_env_contract_paths_and_secret_placeholders():
    env = {
        "SIMHOURS_BASE_URL": "https://sandbox.simhours.example",
        "SIMHOURS_API_KEY": "sandbox-key",
        "FORGE_BASE_URL": "https://sandbox.forge.example",
        "FORGE_API_KEY": "forge-key",
        "OPERATOR_MODEL_BASE_URL": "https://model.example/v1",
        "OPERATOR_MODEL_API_KEY": "model-key",
        "OPERATOR_MODEL_NAME": "approved-model-v1",
        "SIMHOURS_PATHS_JSON": json.dumps(
            {"mail_send": "/custom/mail", "clock": "/custom/clock"}
        ),
        "FORGE_PATHS_JSON": json.dumps({"submit_order": "/custom/orders"}),
        "OPERATOR_SOURCE_TOKEN": "phase4-env-source-token",
        "OPERATOR_OWNER_TOKEN": "phase4-env-owner-token",
        "OPERATOR_STAKEHOLDER_TOKEN": "phase4-env-stakeholder-token",
        "OPERATOR_HTTP_TIMEOUT_SECONDS": "7.5",
    }
    settings = Settings.from_profile("simhours-sandbox", env=env)
    assert settings.offline is False
    assert settings.sandbox_only is True
    assert settings.simhours_base_url == "https://sandbox.simhours.example"
    assert settings.simhours_api_key == "sandbox-key"
    assert settings.forge_base_url == "https://sandbox.forge.example"
    assert settings.forge_api_key == "forge-key"
    assert settings.model_api_key == "model-key"
    assert settings.model_name == "approved-model-v1"
    assert settings.extra["simhours_paths"]["mail_send"] == "/custom/mail"
    assert settings.extra["forge_paths"]["submit_order"] == "/custom/orders"
    assert settings.extra["http_timeout_seconds"] == 7.5

    with pytest.raises(ConfigError, match="SIMHOURS_PATHS_JSON"):
        Settings.from_profile(
            "simhours-sandbox",
            env=env | {"SIMHOURS_PATHS_JSON": "not-json"},
        )
    with pytest.raises(ConfigError, match="OPERATOR_MODEL_API_KEY"):
        Settings.from_profile(
            "simhours-sandbox",
            env={k: v for k, v in env.items() if k != "OPERATOR_MODEL_API_KEY"},
        )


def test_create_app_external_profile_wires_http_services_and_approved_model(
    contract_server, tmp_path, seed_prospect
):
    server = contract_server
    settings = _settings(
        server,
        tmp_path,
        auto_process=True,
        model_provider="approved",
        model_base_url=f"{server.base_url}/v1",
        model_api_key=TEST_KEY,
        model_name="fixture-model",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert isinstance(app.state.services, ExternalServices)
        assert isinstance(app.state.model, ApprovedChatModel)
        assert client.get("/health").json() == {
            "status": "ok",
            "profile": "simhours-sandbox",
        }
        seed_prospect(app.state.service)
        accepted_event = app.state.service.ingest_event(
            InboundEvent(
                event_id="evt-phase4-external-reply",
                source="local_market",
                external_event_id="phase4-external-reply",
                type=InboundEventType.REPLY,
                received_at=datetime.fromisoformat("2026-01-05T08:00:00+00:00"),
                prospect_id="synthetic-team",
                contact_id="synthetic-contact",
                text="Can you tell me more about scope?",
                metadata={"product_id": "forge"},
            ),
            settings.source_token,
        )
        assert accepted_event["status"] == "accepted"
        assert app.state.service.run_until_idle()["processed"] >= 1
        action = app.state.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_type='reply'"
        )
        assert action is not None
        assert action["status"] in {"sent", "reconciled"}
        assert action["receipt_id"]
        assert len(server.state.mail) == 1
        assert server.state.mail[action["operation_id"]]
        assert server.calls("GET", "/v1/clock")
        assert server.calls("POST", "/v1/chat/completions")
        assert server.calls("POST", "/v1/mail/messages")
