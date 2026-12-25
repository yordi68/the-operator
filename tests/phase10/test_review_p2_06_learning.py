"""P2-06: rejections, edits and missed forecasts are scoped learning that changes later work."""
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


def _quote_action(db, prospect_id: str):
    return db.fetch_one(
        "SELECT * FROM outbox_actions WHERE prospect_id=? AND action_type='quote' "
        "ORDER BY rowid DESC LIMIT 1",
        (prospect_id,),
    )


def test_owner_rejection_is_scoped_memory_that_changes_later_work_and_is_forgotten(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"weekly_report_interval_days": 30})
    service = harness.service
    seed_prospect(service)
    seed_prospect(
        service,
        prospect_id="other-team",
        contact_id="other-contact",
        company="Other Team",
    )

    for event_id, prospect_id, contact_id in (
        ("evt-p2-06-reject-a-1", "synthetic-team", "synthetic-contact"),
        ("evt-p2-06-reject-b-1", "other-team", "other-contact"),
    ):
        queued = service.ingest_event(
            make_event(
                event_id,
                "reply",
                event_id=event_id,
                prospect_id=prospect_id,
                contact_id=contact_id,
                text="How much does the pilot cost?",
            ),
            harness.settings.source_token,
        )
        assert queued["status"] == "accepted"
    service.run_until_idle()
    rejected_action = _quote_action(harness.db, "synthetic-team")
    approval = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'",
        (rejected_action["action_id"],),
    )
    assert approval is not None
    reason = "OWNER_REJECT_MARKER_6F2 owner declined the quote for Casey Prospect"
    result = _owner(
        service,
        "p2-06-reject-a",
        "reject_approval",
        approval_id=approval["approval_id"],
        reason=reason,
    )
    assert result["status"] == "applied"

    feedback = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='synthetic-team' "
        "AND key='owner_feedback:quote' AND forgotten=0 AND superseded_by IS NULL"
    )
    assert len(feedback) == 1
    assert feedback[0]["source_type"] == "owner_feedback"
    assert "OWNER_REJECT_MARKER_6F2" in feedback[0]["value"]
    assert feedback[0]["value"].startswith("rejected:")
    business_leak = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='business' AND value LIKE '%OWNER_REJECT_MARKER_6F2%'"
    )
    assert business_leak == []
    other_feedback = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='other-team' "
        "AND key LIKE 'owner_feedback:%'"
    )
    assert other_feedback == []

    recorded = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='memory' AND prospect_id='synthetic-team' ORDER BY rowid"
        )
    ]
    assert any(item.get("event") == "owner_feedback_recorded" for item in recorded)
    assert any(
        "OWNER_REJECT_MARKER_6F2" in json.dumps(item)
        for row in harness.db.fetch_all("SELECT data FROM traces")
        for item in [json.loads(row["data"])]
    )

    # A later quote request for the same prospect hands back to the owner
    # instead of repeating the rejected action.
    later = service.ingest_event(
        make_event(
            "evt-p2-06-reject-a-2",
            "reply",
            event_id="evt-p2-06-reject-a-2",
            prospect_id="synthetic-team",
            contact_id="synthetic-contact",
            text="Please send us a quote for the pilot.",
        ),
        harness.settings.source_token,
    )
    assert later["status"] == "accepted"
    service.run_until_idle()
    later_proposals = harness.db.fetch_all(
        "SELECT * FROM proposals WHERE prospect_id='synthetic-team' ORDER BY rowid"
    )
    last_payload = json.loads(later_proposals[-1]["payload"])
    assert last_payload["kind"] == "handoff"
    assert last_payload["handoff_reason"] == "owner_rejected_quote"
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE prospect_id='synthetic-team' "
        "AND action_type='quote'"
    )["c"] == 1
    context_traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='context_assembled' "
            "AND prospect_id='synthetic-team' ORDER BY rowid"
        )
    ]
    assert any(
        section.get("name") == "owner_feedback"
        and "OWNER_REJECT_MARKER_6F2" in section.get("text", "")
        for trace in context_traces
        for section in trace.get("sections", [])
    )
    proposal_traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='proposal' AND prospect_id='synthetic-team' "
            "ORDER BY rowid"
        )
    ]
    assert any(
        trace.get("kind") == "handoff"
        and trace.get("status") == "committed"
        for trace in proposal_traces
    )

    # The other prospect is not affected and never sees the rejection.
    other_later = service.ingest_event(
        make_event(
            "evt-p2-06-reject-b-2",
            "reply",
            event_id="evt-p2-06-reject-b-2",
            prospect_id="other-team",
            contact_id="other-contact",
            text="Please send us a quote for the pilot.",
        ),
        harness.settings.source_token,
    )
    assert other_later["status"] == "accepted"
    service.run_until_idle()
    other_proposals = harness.db.fetch_all(
        "SELECT * FROM proposals WHERE prospect_id='other-team' ORDER BY rowid"
    )
    other_last = json.loads(other_proposals[-1]["payload"])
    assert other_last["kind"] == "quote"
    other_context = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='context_assembled' AND prospect_id='other-team'"
        )
    ]
    assert "OWNER_REJECT_MARKER_6F2" not in json.dumps(other_context)

    forget = parse_owner_command(
        {
            "command_id": "p2-06-forget-prospect",
            "type": "forget_subject",
            "issued_at": service._now().isoformat(),
            "scope": "prospect",
            "scope_id": "synthetic-team",
            "reason": "verified_forget_request",
        }
    )
    forgotten = service.submit_owner_command(forget, service.settings.owner_token)
    assert forgotten["scrub_status"] == "complete"
    assert harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='synthetic-team' "
        "AND forgotten=0"
    ) == []
    all_traces = "\n".join(
        row["data"] for row in harness.db.fetch_all("SELECT data FROM traces")
    )
    assert "OWNER_REJECT_MARKER_6F2" not in all_traces


def test_owner_edit_is_scoped_context_that_changes_later_work_and_is_forgotten(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(settings_overrides={"weekly_report_interval_days": 30})
    service = harness.service
    seed_prospect(service)
    seed_prospect(
        service,
        prospect_id="other-team",
        contact_id="other-contact",
        company="Other Team",
    )
    for event_id, prospect_id, contact_id in (
        ("evt-p2-06-edit-a-1", "synthetic-team", "synthetic-contact"),
        ("evt-p2-06-edit-b-1", "other-team", "other-contact"),
    ):
        service.ingest_event(
            make_event(
                event_id,
                "reply",
                event_id=event_id,
                prospect_id=prospect_id,
                contact_id=contact_id,
                text="How much does the pilot cost?",
            ),
            harness.settings.source_token,
        )
    service.run_until_idle()
    action = _quote_action(harness.db, "synthetic-team")
    marker = "OWNER_EDIT_MARKER_A84"
    edited = _owner(
        service,
        "p2-06-edit-a",
        "edit_draft",
        action_id=action["action_id"],
        new_free_text=marker,
    )
    assert edited["status"] == "applied"

    edit_entries = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='synthetic-team' "
        "AND key='owner_edit:quote_v1' AND forgotten=0 AND superseded_by IS NULL"
    )
    assert len(edit_entries) == 1
    assert edit_entries[0]["value"] == marker
    assert edit_entries[0]["source_type"] == "owner_edit"
    assert harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='business' AND key LIKE 'owner_edit:%'"
    ) == []
    edit_traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='memory' AND prospect_id='synthetic-team'"
        )
    ]
    assert any(item.get("event") == "owner_edit_recorded" for item in edit_traces)

    # Later work for the same prospect reflects the edit.
    service.ingest_event(
        make_event(
            "evt-p2-06-edit-a-2",
            "reply",
            event_id="evt-p2-06-edit-a-2",
            prospect_id="synthetic-team",
            contact_id="synthetic-contact",
            text="Please send us a quote for the pilot.",
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    later_actions = harness.db.fetch_all(
        "SELECT * FROM outbox_actions WHERE prospect_id='synthetic-team' "
        "AND action_type='quote' ORDER BY rowid"
    )
    assert len(later_actions) >= 2
    later_payload = json.loads(later_actions[-1]["payload"])
    assert marker in later_payload["free_text"]
    assert marker in later_payload["rendered"]["body"]
    later_context = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='context_assembled' "
            "AND prospect_id='synthetic-team' ORDER BY rowid"
        )
    ]
    assert any(
        section.get("name") == "owner_edit_notes"
        and marker in section.get("text", "")
        for trace in later_context[-2:]
        for section in trace.get("sections", [])
    )

    # The other prospect does not receive the edit.
    service.ingest_event(
        make_event(
            "evt-p2-06-edit-b-2",
            "reply",
            event_id="evt-p2-06-edit-b-2",
            prospect_id="other-team",
            contact_id="other-contact",
            text="Please send us a quote for the pilot.",
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    other_actions = harness.db.fetch_all(
        "SELECT * FROM outbox_actions WHERE prospect_id='other-team' "
        "AND action_type='quote' ORDER BY rowid"
    )
    assert len(other_actions) >= 2
    other_payload = json.loads(other_actions[-1]["payload"])
    assert marker not in other_payload["free_text"]
    assert marker not in json.dumps(other_payload["rendered"])
    other_context = json.dumps(
        [
            json.loads(row["data"])
            for row in harness.db.fetch_all(
                "SELECT data FROM traces WHERE kind='context_assembled' "
                "AND prospect_id='other-team'"
            )
        ]
    )
    assert marker not in other_context

    forget = parse_owner_command(
        {
            "command_id": "p2-06-forget-edit",
            "type": "forget_subject",
            "issued_at": service._now().isoformat(),
            "scope": "prospect",
            "scope_id": "synthetic-team",
            "reason": "verified_forget_request",
        }
    )
    forgotten = service.submit_owner_command(forget, service.settings.owner_token)
    assert forgotten["scrub_status"] == "complete"
    assert harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='synthetic-team' "
        "AND forgotten=0"
    ) == []
    all_traces = "\n".join(
        row["data"] for row in harness.db.fetch_all("SELECT data FROM traces")
    )
    assert marker not in all_traces


def test_missed_forecast_changes_next_forecast_and_traces_learning(make_harness):
    harness = make_harness()
    service = harness.service
    subject = "qualified_calls_booked:p2-06-test"
    first = service.record_forecast(
        subject=subject,
        predicted=10.0,
        assumptions="first forecast",
        plan_ref="campaign-a",
    )
    assert first["predicted"] == 10.0
    evaluated = service.evaluate_forecast(first["forecast_id"], 4.0)
    assert evaluated["error"] == -6.0

    learning_rows = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='business' AND scope_id='owner' "
        "AND key=? AND forgotten=0 AND superseded_by IS NULL",
        (f"learning:forecast_correction:{subject}",),
    )
    assert len(learning_rows) == 1
    learning = json.loads(learning_rows[0]["value"])
    assert learning["last_error"] == -6.0
    assert learning["adjustment"] == -3.0

    trace_events = [
        json.loads(row["data"]) for row in harness.db.fetch_all("SELECT data FROM traces")
    ]
    recorded = [
        item for item in trace_events if item.get("event") == "forecast_learning_recorded"
    ]
    assert recorded
    assert recorded[-1]["adjustment"] == -3.0
    assert recorded[-1]["error"] == -6.0
    assert recorded[-1]["forecast_id"] == first["forecast_id"]

    second = service.record_forecast(
        subject=subject,
        predicted=10.0,
        assumptions="second forecast after miss",
        plan_ref="campaign-b",
    )
    assert second["raw_predicted"] == 10.0
    assert second["learned_adjustment"] == -3.0
    assert second["predicted"] == 7.0
    stored = harness.db.fetch_one(
        "SELECT * FROM forecasts WHERE forecast_id=?", (second["forecast_id"],)
    )
    assert stored["predicted"] == 7.0
    trace_events = [
        json.loads(row["data"]) for row in harness.db.fetch_all("SELECT data FROM traces")
    ]
    applied = [
        item for item in trace_events if item.get("event") == "forecast_learning_applied"
    ]
    assert applied
    assert applied[-1]["raw_predicted"] == 10.0
    assert applied[-1]["adjustment"] == -3.0
    assert applied[-1]["predicted"] == 7.0
    assert applied[-1]["forecast_id"] == second["forecast_id"]

    # An accurate forecast does not change the next one.
    accurate = service.record_forecast(subject="another-subject", predicted=5.0)
    service.evaluate_forecast(accurate["forecast_id"], 5.0)
    third = service.record_forecast(subject="another-subject", predicted=5.0)
    assert third["predicted"] == 5.0
    assert third["learned_adjustment"] == 0.0
