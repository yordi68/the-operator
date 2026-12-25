"""F-01: a rejected reply is retried a bounded number of times then handed to the owner."""
from __future__ import annotations

import json


def _bad_reply() -> dict:
    return {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": "synthetic-contact",
        "claim_refs": ["forge-c1"],
        "free_text": "We guarantee delivery and a full production migration.",
        "reason": "forbidden free-text claim",
    }


def _good_reply() -> dict:
    return {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": "synthetic-contact",
        "claim_refs": ["forge-c1"],
        "free_text": (
            "Narrowly scoped delivery-harness pilot for one client request/order: "
            "one executable decision-module release gated against a discovered mold's rules."
        ),
        "reason": "valid reply",
    }


def _ingest_reply(service, make_event, harness):
    return service.ingest_event(
        make_event(
            "rejected-reply",
            "reply",
            event_id="evt-rejected-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )


def test_rejected_reply_is_retried_once_then_sends_the_same_reply(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    harness.model.program("engagement.reply", _bad_reply(), count=1)
    harness.model.program("engagement.reply", _good_reply(), count=1)
    queued = _ingest_reply(service, make_event, harness)
    work_id = queued["work_item_id"]

    first = service.process_next()
    assert first["status"] == "deferred"
    assert first["reason"] == "unsupported_claim_in_free_text"
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='reply'"
    )["c"] == 0
    deferred = harness.db.fetch_one(
        "SELECT * FROM work_items WHERE work_item_id=?", (work_id,)
    )
    assert deferred["status"] == "deferred"
    assert deferred["failure_cause"].startswith("reply_rejected:")
    assert deferred["next_retry_at"] is not None
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='owner_notice'"
    )["c"] == 0

    requeued = service.heartbeat_tick()
    assert requeued["requeued_deferred"] == 1
    second = service.process_next()
    assert second["status"] == "done"
    assert service.dispatch_tick()["dispatched"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    outbound = harness.db.fetch_one(
        "SELECT * FROM messages WHERE direction='outbound'"
    )
    assert outbound is not None
    actions = harness.db.fetch_all("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert len(actions) == 1
    assert {row["status"] for row in actions} == {"sent"}
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='owner_notice'"
    )["c"] == 0


def test_bounded_rejected_reply_retries_then_hands_to_owner_with_notice(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    harness.model.program("engagement.reply", _bad_reply(), count=10)
    queued = _ingest_reply(service, make_event, harness)
    work_id = queued["work_item_id"]

    deferred_results = []
    for _ in range(10):
        result = service.process_next()
        if result is None:
            break
        if result.get("status") == "done" and result.get("handed_to_owner"):
            break
        deferred_results.append(result)
        assert result["status"] == "deferred"
        tick = service.heartbeat_tick()
        assert tick.get("requeued_deferred") == 1
    else:
        raise AssertionError("bounded retry did not hand the reply to the owner")

    assert len(deferred_results) == 2
    assert [call["kind"] for call in harness.model.calls] == ["engagement.reply"] * 3
    proposals = harness.db.fetch_all("SELECT * FROM proposals ORDER BY rowid")
    assert len(proposals) == 3
    assert all(row["status"] == "rejected" for row in proposals)
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='reply'"
    )["c"] == 0

    notice = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='owner_notice'"
    )
    assert notice is not None
    assert notice["status"] == "eligible"
    payload = json.loads(notice["payload"])
    assert payload["metadata"]["work_item_id"] == work_id
    assert payload["metadata"]["reason"] == "unsupported_claim_in_free_text"
    assert payload["metadata"]["rejection_count"] == 3
    assert "Bounded retries are exhausted" in payload["body"]
    opportunity = harness.db.fetch_one(
        "SELECT * FROM opportunities WHERE prospect_id='synthetic-team'"
    )
    assert opportunity["stage"] == "handed_to_owner"
    assert opportunity["handoff_reason"] == "reply_rejected_by_checks"
    work = harness.db.fetch_one(
        "SELECT * FROM work_items WHERE work_item_id=?", (work_id,)
    )
    assert work["status"] == "done"

    dispatched = service.dispatch_tick()
    assert dispatched["dispatched"] >= 1
    notices = list(harness.services.approvals.notifications.values())
    assert any("Bounded retries are exhausted" in item["body"] for item in notices)
    assert harness.services.effect_counts()["mail"] == 0
