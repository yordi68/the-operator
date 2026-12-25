"""Phase 2 security/scope regressions from the independent runtime audit."""
from __future__ import annotations

import json
import threading


def _message_output(**overrides):
    payload = {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": "synthetic-contact",
        "claim_refs": ["forge-c1"],
        "free_text": "Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules.",
        "reason": "synthetic security test output",
    }
    payload.update(overrides)
    return payload


def test_research_role_cannot_emit_message_proposal_or_trigger_email(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    harness.model.program(
        "lead.plan",
        {
            "delegations": [
                {
                    "to_agent_id": "research",
                    "task_kind": "research.assess",
                    "objective": "Assess the prospect.",
                    "input_refs": ["synthetic-team"],
                }
            ],
            "rationale": "delegate to research",
        },
        count=1,
    )
    harness.model.program(
        "research.assess",
        _message_output(action_type="first_contact", template_id="first_contact_v1"),
        count=1,
    )
    queued = service.ingest_event(
        make_event("role-bypass", "new_prospect", event_id="evt-role-bypass"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    result = service.process_next()
    assert result["status"] == "done"
    service.dispatch_tick()

    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='proposal' AND agent_id='research' ORDER BY rowid"
        )
    ]
    assert any(
        data.get("event") == "invalid_model_output"
        and data.get("reason") == "proposal_kind_not_allowed_for_role"
        for data in traces
    )


def test_message_kind_cannot_be_paired_with_book_call_action_type(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "action-kind-mismatch",
            "reply",
            event_id="evt-action-kind-mismatch",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    harness.model.program(
        "engagement.reply",
        _message_output(action_type="book_call", payload={"slot": "2026-12-24T14:00:00+00:00"}),
        count=1,
    )
    result = service.process_next()
    assert result["status"] == "done"
    service.dispatch_tick()
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.services.effect_counts()["calendar"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='proposal'")
    ]
    assert any(data.get("reason") == "schema_validation" for data in traces)


def test_cross_contact_recipient_and_claimed_origin_spoof_are_rejected(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(
        service,
        contacts=[
            {
                "contact_id": "synthetic-contact",
                "name": "Casey Prospect",
                "role": "Engineering Lead",
                "email": "synthetic-contact@market.example",
                "consent": "unknown",
            },
            {
                "contact_id": "other-contact",
                "name": "Second Contact",
                "role": "Finance",
                "email": "other-contact@market.example",
                "consent": "unknown",
            },
        ],
    )
    queued = service.ingest_event(
        make_event(
            "cross-contact",
            "reply",
            event_id="evt-cross-contact",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    harness.model.program(
        "engagement.reply",
        _message_output(recipient_id="other-contact"),
        count=1,
    )
    service.process_next()
    service.dispatch_tick()
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='proposal'")
    ]
    assert any(data.get("reason") == "recipient_out_of_scope" for data in traces)

    spoof_harness = make_harness(db_name="spoof.sqlite")
    seed_prospect(spoof_harness.service)
    queued = spoof_harness.service.ingest_event(
        make_event(
            "origin-spoof",
            "reply",
            event_id="evt-origin-spoof",
            text="Can you tell me more about the scope?",
        ),
        spoof_harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    spoof_harness.model.program(
        "engagement.reply",
        _message_output(claimed_origin="manual"),
        count=1,
    )
    spoof_harness.service.process_next()
    spoof_harness.service.dispatch_tick()
    assert spoof_harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert spoof_harness.services.effect_counts()["mail"] == 0
    traces = [
        json.loads(row["data"])
        for row in spoof_harness.db.fetch_all("SELECT data FROM traces WHERE kind='proposal'")
    ]
    assert any(
        data.get("reason") == "identity_field_mismatch" and data.get("field") == "claimed_origin"
        for data in traces
    )


def test_builtin_delegation_task_kind_is_validated(make_harness, make_event, seed_prospect):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    harness.model.program(
        "lead.plan",
        {
            "delegations": [
                {
                    "to_agent_id": "research",
                    "task_kind": "engagement.reply",
                    "objective": "Emit a reply from the research role.",
                    "input_refs": ["synthetic-team"],
                }
            ],
            "rationale": "invalid cross-role task kind",
        },
        count=1,
    )
    queued = service.ingest_event(
        make_event("bad-delegation", "new_prospect", event_id="evt-bad-delegation"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    result = service.process_next()
    assert result["status"] == "done"
    assert result.get("delegations") == 0
    service.dispatch_tick()
    assert [(call["kind"], call["agent_id"]) for call in harness.model.calls] == [
        ("lead.plan", "lead")
    ]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='delegation'")
    ]
    assert any(
        data.get("event") == "delegation_rejected"
        and data.get("reason") == "task_not_allowed_for_agent"
        for data in traces
    )


def test_pending_delegation_is_revalidated_after_registry_change(
    make_harness, make_event, seed_prospect
):
    from operator_agent.registries.defaults import AGENTS_DEFAULT

    harness = make_harness(
        faults={"crash_after_lead"},
        settings_overrides={"lease_ttl_seconds": 30},
    )
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "pending-revalidation",
            "new_prospect",
            event_id="evt-pending-revalidation",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]
    crashed = service.process_next()
    assert crashed["status"] == "error"
    research_entry = next(item for item in AGENTS_DEFAULT if item["agent_id"] == "research")
    retired = dict(research_entry)
    retired["version"] = "2.0.0"
    retired["status"] = "retired"
    service.registry.insert_entry("agent", retired, status="retired", supersede=True)

    harness.clock.advance(seconds=31)
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=harness.model,
    )
    result = restarted.service.process_next()
    assert result["status"] == "quarantined"
    assert result["work_item_id"] == work_id
    assert result["cause"].startswith("invalid_pending_delegation:")
    work = harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_id,))
    assert work["status"] == "dead_letter"
    assert harness.services.effect_counts()["mail"] == 0


def test_lease_expiry_during_model_call_fences_without_effects(
    make_harness, make_event, seed_prospect, pausing_model_cls
):
    model = pausing_model_cls()
    harness = make_harness(
        model=model,
        settings_overrides={"lease_ttl_seconds": 30},
    )
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "lease-during-call",
            "reply",
            event_id="evt-lease-during-call",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    result = {}

    def run_work():
        result["value"] = service.process_next()

    thread = threading.Thread(target=run_work)
    thread.start()
    assert model.entered.wait(timeout=5)
    harness.clock.advance(seconds=31)
    model.release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert result["value"]["status"] == "fenced"
    assert result["value"]["reason"] == "stale_lease"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    work = harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (queued["work_item_id"],))
    assert work["status"] == "queued"


def test_scratch_ls_edit_and_fail_closed_tool_scope(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "scratch-edit",
            "reply",
            event_id="evt-scratch-edit",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]
    path = f"/work/{work_id}/notes.txt"

    def tool_call(name, args):
        return {"tool_calls": [{"name": name, "args": args}]}

    harness.model.program("engagement.reply", tool_call("write_file", {"file_path": path, "content": "alpha"}), count=1)
    harness.model.program("engagement.reply", tool_call("edit_file", {"file_path": path, "old_string": "alpha", "new_string": "beta"}), count=1)
    harness.model.program("engagement.reply", tool_call("ls", {"path": f"/work/{work_id}"}), count=1)
    harness.model.program("engagement.reply", tool_call("read_file", {"file_path": path}), count=1)
    harness.model.program("engagement.reply", tool_call("read_file", {"file_path": "/work/../etc/passwd"}), count=1)
    harness.model.program("engagement.reply", tool_call("read_prospect_thread", {"contact_id": "contact-other"}), count=1)
    harness.model.program("engagement.reply", _message_output(), count=1)
    run = service.run_until_idle()
    assert run["processed"] == 1
    assert run["dispatched"] == 1
    invocations = [
        (row["tool_name"], row["allowed"], row["reason"])
        for row in harness.db.fetch_all("SELECT * FROM tool_invocations ORDER BY id")
    ]
    assert invocations == [
        ("write_file", 1, "allowed"),
        ("edit_file", 1, "allowed"),
        ("ls", 1, "allowed"),
        ("read_file", 1, "allowed"),
        ("read_file", 0, "path_out_of_scope"),
        ("read_prospect_thread", 0, "cross_contact_scope"),
    ]
    read_trace = next(
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='tool_call' ORDER BY rowid")
        if json.loads(row["data"]).get("tool_name") == "read_file"
        and json.loads(row["data"]).get("allowed") is True
    )
    assert "beta" in read_trace.get("result_preview", "")
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
