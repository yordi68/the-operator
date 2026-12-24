"""Phase 2 behavioral tests on the current scripted service path.

Ported from the prototype ``AgentRuntime``/``ScriptedRoleModel`` tests onto
``OperatorService`` + ``ScriptedModel`` + ``ContextAssembler``. These
assertions are re-proven with the LangChain/Deep Agents SDK runtime in Phase 2.
"""
import json

import pytest

from operator_agent.model.scripted import ScriptedModel


def test_new_prospect_lead_delegates_to_research_then_engagement_first_contact(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    token = harness.settings.source_token
    queued = harness.service.ingest_event(
        make_event("new-prospect", "new_prospect", event_id="evt-new-prospect"), token
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]

    harness.service.run_until_idle()

    calls = harness.model.calls
    assert [call["kind"] for call in calls] == [
        "lead.plan",
        "research.assess",
        "engagement.first_contact",
    ]
    assert [call["agent_id"] for call in calls] == ["lead", "research", "prospect_engagement"]
    assert all(call["work_item_id"] == work_id for call in calls[:2])

    proposals = harness.db.fetch_all("SELECT kind, status FROM proposals ORDER BY rowid")
    assert [(row["kind"], row["status"]) for row in proposals] == [
        ("research_finding", "committed"),
        ("message", "committed"),
    ]

    delegation = harness.db.fetch_one(
        "SELECT * FROM traces WHERE kind='delegation' AND work_item_id=?", (work_id,)
    )
    assert delegation is not None
    data = json.loads(delegation["data"])
    assert data["event"] == "delegated"
    assert data["to_agent_id"] == "research"
    assert data["causal_work_item_id"] == work_id

    context_traces = harness.db.fetch_all(
        "SELECT agent_id, data FROM traces WHERE kind='context_assembled' ORDER BY rowid"
    )
    by_agent = {row["agent_id"]: json.loads(row["data"]) for row in context_traces}
    assert set(by_agent) == {"lead", "research", "prospect_engagement"}
    assert by_agent["lead"]["budget_tokens"] == 4000
    assert by_agent["research"]["budget_tokens"] == 4000
    assert by_agent["prospect_engagement"]["budget_tokens"] == 3400
    for data in by_agent.values():
        assert data["sections"]
        assert data["measured_tokens"] <= data["budget_tokens"]
        assert data["source_ids"]

    checkpoints = harness.db.fetch_all(
        "SELECT state FROM checkpoints WHERE work_item_id=? ORDER BY step", (work_id,)
    )
    stages = [json.loads(row["state"])["stage"] for row in checkpoints]
    assert stages == ["awaiting_specialist", "specialist_returned"]

    work_rows = harness.db.fetch_all("SELECT purpose, status FROM work_items ORDER BY rowid")
    assert {(row["purpose"], row["status"]) for row in work_rows} == {
        ("new_prospect", "done"),
        ("first_contact", "done"),
    }
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='first_contact'")
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    opportunity = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id=?", ("synthetic-team",))
    assert opportunity["stage"] == "contacted"
    assert opportunity["product_id"] == "forge"
    assert harness.services.effect_counts()["mail"] == 1
    outbound = harness.db.fetch_all("SELECT * FROM messages WHERE direction='outbound'")
    assert len(outbound) == 1
    assert json.loads(outbound[0]["metadata"])["product_id"] == "forge"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1


def test_routine_reply_routes_directly_to_engagement_without_lead(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event(
            "routine-reply",
            "reply",
            event_id="evt-routine-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"

    harness.service.run_until_idle()

    assert [call["kind"] for call in harness.model.calls] == ["engagement.reply"]
    assert [call["agent_id"] for call in harness.model.calls] == ["prospect_engagement"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM traces WHERE kind='delegation'")["c"] == 0
    proposals = harness.db.fetch_all("SELECT kind, status FROM proposals")
    assert [(row["kind"], row["status"]) for row in proposals] == [("message", "committed")]
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1


def test_restart_resumes_from_checkpoint_without_repeating_completed_roles(
    make_harness, make_event, seed_prospect
):
    model_one = ScriptedModel()
    model_one.program("research.assess", RuntimeError("synthetic interruption after lead checkpoint"), count=1)
    harness = make_harness(
        model=model_one,
        settings_overrides={"lease_ttl_seconds": 30},
    )
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event("interrupted-new", "new_prospect", event_id="evt-interrupted-new"),
        harness.settings.source_token,
    )
    work_id = queued["work_item_id"]

    failed = harness.service.process_next()

    assert failed["status"] == "error"
    assert [call["kind"] for call in model_one.calls] == ["lead.plan", "research.assess"]
    assert [call["status"] for call in model_one.calls] == ["ok", "error"]
    checkpoint = harness.db.fetch_one(
        "SELECT state FROM checkpoints WHERE work_item_id=? ORDER BY step DESC LIMIT 1", (work_id,)
    )
    state = json.loads(checkpoint["state"])
    assert state["stage"] == "awaiting_specialist"
    assert state["delegation"]["to_agent_id"] == "research"
    old_lease = harness.db.fetch_one(
        "SELECT * FROM leases WHERE prospect_id='synthetic-team' ORDER BY rowid DESC LIMIT 1"
    )
    old_run = harness.db.fetch_one("SELECT * FROM runs WHERE lease_id=?", (old_lease["lease_id"],))
    assert old_lease["status"] == "active"
    assert old_run["status"] == "running"

    harness.clock.advance(seconds=31)
    model_two = ScriptedModel()
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=model_two,
    )
    restarted.service.run_until_idle()

    assert [call["kind"] for call in model_two.calls] == ["research.assess", "engagement.first_contact"]
    assert "lead.plan" not in [call["kind"] for call in model_two.calls]
    assert harness.db.fetch_one("SELECT status FROM leases WHERE lease_id=?", (old_lease["lease_id"],))["status"] == "expired"
    assert harness.db.fetch_one("SELECT status FROM runs WHERE run_id=?", (old_run["run_id"],))["status"] == "fenced"
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1


def _message_output(**overrides):
    payload = {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": "synthetic-contact",
        "claim_refs": ["forge-c1"],
        "free_text": "Synthetic reply grounded in an approved claim.",
        "reason": "synthetic model output",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    ("bad_output", "expected"),
    [
        (_message_output(claim_refs=["claim-without-evidence"]), ("rejected", "unknown_claim_ref")),
        (_message_output(template_id="invented_template"), ("rejected", "unknown_template")),
        (
            _message_output(free_text="We guarantee delivery and a full production migration."),
            ("rejected", "unsupported_claim_in_free_text"),
        ),
        (_message_output(call_tool="place_order"), ("invalid", "invalid_model_output")),
        (
            {
                "action_type": "reply",
                "template_id": "reply_v1",
                "recipient_id": "synthetic-contact",
                "claim_refs": ["forge-c1"],
                "free_text": "Missing kind",
            },
            ("invalid", "invalid_model_output"),
        ),
        (_message_output(proposal_kind="made_up_kind"), ("invalid", "invalid_model_output")),
        ("not-an-object", ("invalid", "invalid_model_output")),
    ],
    ids=[
        "unknown-claim-ref",
        "unregistered-template",
        "forbidden-free-text-claim",
        "extra-action-field",
        "missing-kind",
        "unknown-kind",
        "non-object-output",
    ],
)
def test_invalid_programmed_model_output_is_rejected_without_effect(
    make_harness, make_event, seed_prospect, bad_output, expected
):
    harness = make_harness()
    seed_prospect(harness.service)
    harness.model.program("engagement.reply", bad_output, count=1)
    queued = harness.service.ingest_event(
        make_event("bad-output", "reply", event_id="evt-bad-output", text="Can you tell me more?"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"

    harness.service.run_until_idle()

    assert len(harness.model.calls) == 1
    assert harness.model.calls[0]["kind"] == "engagement.reply"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0
    assert all(count == 0 for count in harness.services.effect_counts().values())
    proposals = harness.db.fetch_all("SELECT * FROM proposals")
    if expected[0] == "rejected":
        assert len(proposals) == 1
        assert proposals[0]["status"] == "rejected"
        assert proposals[0]["rejected_reason"] == expected[1]
    else:
        assert proposals == []
        traces = harness.db.fetch_all("SELECT data FROM traces WHERE kind='proposal'")
        assert any(json.loads(row["data"]).get("event") == "invalid_model_output" for row in traces)


def test_programmed_output_claiming_another_role_is_rejected_without_effect(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    harness.model.program("engagement.reply", _message_output(agent_id="pilot_delivery"), count=1)
    queue = harness.service.ingest_event(
        make_event("role-spoof", "reply", event_id="evt-role-spoof", text="Can you tell me more?"),
        harness.settings.source_token,
    )
    assert queue["status"] == "accepted"

    harness.service.run_until_idle()

    assert harness.services.effect_counts()["mail"] == 0
    proposals = harness.db.fetch_all("SELECT * FROM proposals")
    for row in proposals:
        assert row["status"] == "rejected" or json.loads(row["payload"]).get("agent_id") == "prospect_engagement"


@pytest.mark.parametrize(
    ("need_type", "expected_product", "expected_claim"),
    [
        ("forge", "forge", "forge-c1"),
        ("acceptance_review", "acceptance-review", "review-c1"),
    ],
    ids=["forge-prospect", "acceptance-review-prospect"],
)
def test_cold_reply_without_product_metadata_resolves_prospect_product(
    make_harness, make_event, seed_prospect, need_type, expected_product, expected_claim
):
    harness = make_harness()
    seed_prospect(
        harness.service,
        need_type=need_type,
        budget_credits=1000,
        need_summary="needs one scoped pilot or acceptance review",
    )
    queued = harness.service.ingest_event(
        make_event(
            f"cold-reply-{need_type}",
            "reply",
            event_id=f"evt-cold-reply-{need_type}",
            text="Can you tell me more about the scope?",
            metadata={},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"

    harness.service.run_until_idle()

    assert [call["kind"] for call in harness.model.calls] == ["engagement.reply"]
    proposal_row = harness.db.fetch_one("SELECT * FROM proposals ORDER BY rowid DESC LIMIT 1")
    assert proposal_row["status"] == "committed"
    proposal = json.loads(proposal_row["payload"])
    assert proposal["product_id"] == expected_product
    assert proposal["claim_refs"][0] == expected_claim
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    action_payload = json.loads(action["payload"])
    assert action_payload["product_id"] == expected_product
    assert action_payload["claim_refs"][0] == expected_claim
    message = harness.db.fetch_one("SELECT * FROM messages WHERE direction='outbound'")
    assert message is not None
    assert json.loads(message["metadata"])["product_id"] == expected_product
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1


def test_second_product_runs_through_the_same_workflow_by_registry_configuration(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seeded = seed_prospect(
        harness.service,
        need_type="acceptance_review",
        budget_credits=1000,
        need_summary="needs acceptance criteria reviewed for one backlog item",
    )
    token = harness.settings.source_token
    queued = harness.service.ingest_event(
        make_event("review-new", "new_prospect", event_id="evt-review-new"),
        token,
    )
    assert queued["status"] == "accepted"
    harness.service.run_until_idle()

    assert [call["kind"] for call in harness.model.calls] == [
        "lead.plan",
        "research.assess",
        "engagement.first_contact",
    ]
    research = harness.db.fetch_one("SELECT * FROM proposals WHERE kind='research_finding'")
    research_payload = json.loads(research["payload"])
    assert research_payload["fit"] == "fit"
    assert research_payload["product_id"] == "acceptance-review"
    opportunity = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id=?", ("synthetic-team",))
    assert opportunity["product_id"] == "acceptance-review"
    assert opportunity["stage"] == "contacted"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='first_contact'")
    assert action is not None
    assert json.loads(action["payload"])["product_id"] == "acceptance-review"
    message = harness.db.fetch_one("SELECT * FROM messages WHERE direction='outbound'")
    assert message is not None
    assert json.loads(message["metadata"])["product_id"] == "acceptance-review"
    assert "acceptance" in message["body"].lower()
    assert harness.services.effect_counts()["mail"] == 1

    quote = harness.service.ingest_event(
        make_event(
            "review-quote",
            "reply",
            event_id="evt-review-quote",
            text="How much does the acceptance review cost?",
            metadata={"product_id": "acceptance-review"},
        ),
        token,
    )
    assert quote["status"] == "accepted"
    harness.service.run_until_idle()
    quote_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='quote'")
    assert quote_action is not None
    assert quote_action["price_credits"] == 150
    assert quote_action["status"] == "pending_approval"
    approval = harness.db.fetch_one("SELECT * FROM approvals WHERE action_id=?", (quote_action["action_id"],))
    assert approval["product_id"] == "acceptance-review"
    assert approval["price_credits"] == 150
    assert harness.services.effect_counts()["mail"] == 1
