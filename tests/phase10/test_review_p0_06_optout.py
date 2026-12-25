"""P0-06: common explicit opt-outs suppress, unclear ones hold, ordinary "stop" does not."""
from __future__ import annotations

import json

import pytest


def _queue_reply_action(harness, make_event, seed_prospect, event_id: str) -> dict:
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event(
            f"{event_id}-base",
            "reply",
            event_id=f"evt-{event_id}-base",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    processed = harness.service.process_next()
    assert processed["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None and action["status"] == "eligible"
    assert harness.services.effect_counts()["mail"] == 0
    return action


@pytest.mark.parametrize(
    "text",
    [
        "Please don't email me again",
        "Stop sending these",
        "Do not email me",
        "Please stop",
    ],
)
def test_common_explicit_opt_out_phrases_suppress_before_any_further_send(
    make_harness, make_event, seed_prospect, text
):
    harness = make_harness()
    service = harness.service
    action = _queue_reply_action(harness, make_event, seed_prospect, "explicit")
    calls_before = len(harness.model.calls)

    result = service.ingest_event(
        make_event(
            "explicit-optout",
            "reply",
            event_id="evt-explicit-optout",
            text=text,
        ),
        harness.settings.source_token,
    )

    assert result["status"] == "accepted"
    assert result["suppression_id"]
    assert result["model_calls"] == 0
    assert len(harness.model.calls) == calls_before
    suppression = harness.db.fetch_one(
        "SELECT * FROM contact_suppressions WHERE contact_id='synthetic-contact' AND active=1"
    )
    assert suppression is not None
    assert suppression["reason"] == "explicit_opt_out"
    assert suppression["source_event_id"] == "evt-explicit-optout"
    assert harness.db.fetch_one(
        "SELECT consent FROM contacts WHERE contact_id='synthetic-contact'"
    )["consent"] == "opted_out"

    blocked = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert blocked["status"] == "blocked"
    assert blocked["held_reason"] == "contact_opted_out"
    assert blocked["receipt_id"] is None

    service.dispatch_tick()
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM attempts WHERE action_id=?", (action["action_id"],)
    )["c"] == 0


@pytest.mark.parametrize(
    "text",
    [
        "I might want fewer emails, not sure yet.",
        "Can you slow down the emails?",
        "Please stop asking me about the demo.",
        "Stop it.",
    ],
)
def test_unclear_opt_out_holds_contact_and_notifies_owner_before_any_further_send(
    make_harness, make_event, seed_prospect, text
):
    harness = make_harness()
    service = harness.service
    action = _queue_reply_action(harness, make_event, seed_prospect, "ambiguous")
    calls_before = len(harness.model.calls)

    result = service.ingest_event(
        make_event(
            "ambiguous-optout",
            "reply",
            event_id="evt-ambiguous-optout",
            text=text,
        ),
        harness.settings.source_token,
    )

    assert result["status"] == "accepted"
    assert result["hold_id"]
    assert result["model_calls"] == 0
    assert len(harness.model.calls) == calls_before
    hold = harness.db.fetch_one(
        "SELECT * FROM contact_holds WHERE contact_id='synthetic-contact' AND status='active'"
    )
    assert hold is not None
    assert hold["reason"] == "ambiguous_opt_out"
    assert hold["source_event_id"] == "evt-ambiguous-optout"

    blocked = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert blocked["status"] == "blocked"
    assert blocked["held_reason"] == "contact_on_hold"
    assert blocked["receipt_id"] is None

    notice = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='owner_notice' AND prospect_id='synthetic-team'"
    )
    assert notice is not None
    assert notice["payload_hash"]
    notice_payload = json.loads(notice["payload"])
    assert notice_payload["metadata"]["hold_id"] == hold["hold_id"]

    dispatched = service.dispatch_tick()
    assert dispatched["dispatched"] != 0  # the owner notice goes out, never contact mail
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 0
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM attempts WHERE action_id=?", (action["action_id"],)
    )["c"] == 0


def test_ordinary_reply_containing_stop_is_not_suppressed_or_held(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)

    result = service.ingest_event(
        make_event(
            "ordinary-stop",
            "reply",
            event_id="evt-ordinary-stop",
            text="We want to stop wasting time on flaky tests.",
        ),
        harness.settings.source_token,
    )

    assert result["status"] == "accepted"
    assert result.get("work_item_id")
    assert not result.get("suppression_id")
    assert not result.get("hold_id")
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM contact_suppressions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM contact_holds")["c"] == 0

    service.run_until_idle()

    assert any(call["kind"] == "engagement.reply" for call in harness.model.calls)
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    assert harness.services.effect_counts()["mail"] == 1
    work = harness.db.fetch_one(
        "SELECT * FROM work_items WHERE work_item_id=?", (result["work_item_id"],)
    )
    assert work["status"] == "done"
    assert work["failure_cause"] != "superseded_by_opt_out"


@pytest.mark.parametrize(
    "text", ["Leave us alone", "I'd rather you didn't contact me anymore", "Please remove us"]
)
def test_further_clear_opt_out_wording_is_explicit(text):
    from operator_agent.worker.service import EXPLICIT_OPTOUT_RE

    assert EXPLICIT_OPTOUT_RE.search(text)
