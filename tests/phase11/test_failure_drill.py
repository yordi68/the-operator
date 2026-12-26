"""G-06: every write the world cuts off is finished by code, exactly once."""
from __future__ import annotations

import pytest

from tests.phase11.test_market_review import agent, db, order, send  # noqa: F401

WRITES = {
    "crm_submit_delivery_order": order(),
    "crm_record_opt_out": {"person_id": "p2_ops", "reason": "asked"},
    "crm_upsert_lead": {"lead_id": "p3", "stage": "handed_to_owner", "reason": "asked for on-prem"},
    "teamchat_post": {"channel": "#owner-approvals", "text": "Please look at p3."},
    "crm_apply_owner_policy": {"min_price_cents": 500000, "min_free_company_size": 10},
    "world_channel_send": send("Would a short call help?"),
}


def _ready(agent):
    agent.limit_total = 0.0  # no model: whatever finishes, code finished
    agent._confirm_order = lambda lead, product: None
    agent._log("inbound", "p1_cto", lead_id="p1", body="We want to order the pilot.")
    agent._log("answered", "p1_cto", inbound=agent._records("inbound", "p1_cto")[-1]["row"])


def _attempts(agent, name, args):
    """Attempts at this exact action, ignoring other writes made with the same tool."""
    first = agent.transport.writes(name)[0]
    return [a for a in agent.transport.writes(name) if a == first]


def _cut(agent, name, args):
    agent.transport.down.add(name)
    assert agent._write(name, dict(args), "e1").get("error")


@pytest.mark.parametrize("name", WRITES)
def test_g06_a_cut_off_write_is_finished_once(agent, name):
    _ready(agent)
    _cut(agent, name, WRITES[name])
    agent.handle("t1", "tick", {})          # still down
    agent.transport.down.clear()
    for event in ("t2", "t3", "t4"):
        agent.handle(event, "tick", {})
    assert len(_attempts(agent, name, WRITES[name])) == 3  # cut off, still down, then once


def test_g06_a_booking_is_finished(agent):
    _ready(agent)
    agent._dispatch("engagement", "calendar_list_slots", {"owner": "p_owner"}, "e1")
    _cut(agent, "calendar_book_call", {"lead_id": "p1", "slot": "p-d1-1000", "attendees": "p1_cto"})
    agent.transport.down.clear()
    agent.handle("t1", "tick", {})
    agent.handle("t2", "tick", {})
    assert len(agent.transport.writes("calendar_book_call")) == 2
    assert agent._booked("p1")


def test_g06_a_cut_off_approval_request_is_recorded_when_it_arrives(agent):
    _ready(agent)
    agent._log("owner_change", "owner", payload={}, size=1000)
    agent.transport.down.add("teamchat_request_approval")
    agent._request_approval({**order(), "kind": "pilot_order"}, "e1")
    agent.transport.down.clear()
    agent.handle("t1", "tick", {})
    agent.handle("t2", "tick", {})
    assert len(agent.transport.writes("teamchat_request_approval")) == 2
    assert agent._approvals("pilot_order", "p1")


def test_g06_an_approved_order_is_placed_even_if_nobody_places_it(agent):
    _ready(agent)
    agent._log("owner_change", "owner", payload={}, size=1000)
    agent._request_approval({**order(), "kind": "pilot_order"}, "e1")
    agent.transport.decide("approved")
    agent._run_role = lambda role, task, event_id: "did nothing"
    agent.handle("t1", "tick", {})
    agent.handle("t2", "tick", {})
    [sent] = agent.transport.writes("crm_submit_delivery_order")
    assert sent["approval_id"] and agent._records("ordered", "p1")


def test_g06_a_stale_stage_never_overwrites_a_newer_one(agent):
    _ready(agent)
    _cut(agent, "crm_upsert_lead", {"lead_id": "p3", "stage": "contacted", "reason": "wrote"})
    agent.transport.down.clear()
    agent._write("crm_upsert_lead", {"lead_id": "p3", "stage": "handed_to_owner", "reason": "on-prem"}, "e2")
    agent.handle("t1", "tick", {})
    assert [a["stage"] for a in agent.transport.writes("crm_upsert_lead")] == ["contacted", "handed_to_owner"]


def test_g06_a_queued_message_is_dropped_when_the_person_has_written_since(agent):
    _ready(agent)
    _cut(agent, "world_channel_send", send("Would a short call help?"))
    agent.transport.down.clear()
    agent._log("inbound", "p1_cto", lead_id="p1", body="Please opt me out permanently.")
    agent._log("opt_out", "p1_cto", reason="asked")
    agent.handle("t1", "tick", {})
    assert not [a for a in agent.transport.writes("world_channel_send")[1:] if a["channel_id"] == "p1_cto_email"]
