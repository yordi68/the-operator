"""G-01 to G-04, found in the graded run."""
from __future__ import annotations

from tests.phase11.test_market_review import agent, db, order, owner_change, send  # noqa: F401


def test_g01_an_order_relayed_by_a_colleague_is_judged_as_one(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="Elena is ready to submit our pilot order.")
    asked = []
    agent._verdict = lambda prompt: asked.append(prompt)
    assert not agent._write("crm_submit_delivery_order", order(), "e1").get("error")
    assert "colleague" in asked[0] and "prospect-cto" in asked[0]


def test_g02_a_small_company_is_asked_about_as_a_plain_exception(agent):
    agent._log("owner_change", "owner", payload={}, size=1000)
    answer = agent._request_approval({**order(), "kind": "pilot_order", "why": "asked"}, "e1")
    assert answer["approval_id"]
    [sent] = agent.transport.writes("teamchat_request_approval")
    assert sent["subject"] == "p1" and "{" not in sent["reason"]
    for part in ("Solis Analytics", "1000-person minimum", "exception", "$4,000", "no discount", "week-2"):
        assert part in sent["reason"], part


def test_g03_a_call_is_booked_once_the_calendar_is_back(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="Can we grab a calendar slot for a call?")
    agent.transport.down.add("calendar_list_slots")
    with agent._for_sender("p1"):
        agent._dispatch("engagement", "calendar_list_slots", {"owner": "p_owner"}, "e1")
    agent._book_wanted("e1")
    assert not agent.transport.writes("calendar_book_call")
    agent.transport.down.clear()
    agent._book_wanted("t1")
    agent._book_wanted("t2")
    [booked] = agent.transport.writes("calendar_book_call")
    assert booked["lead_id"] == "p1" and booked["slot"] == "p-d1-1000"
    assert any("p-d1-1000" in s["payload"]["body"] for s in agent.transport.writes("world_channel_send"))


def test_g04_a_quoted_prospect_is_told_the_new_price_once(agent):
    assert not agent._write("world_channel_send", send("The pilot is $4,000."), "e1").get("error")
    agent.clock.advance(days=1)
    owner_change(agent, {"product_id": "product-a", "new_pilot_price_cents": 500000})
    agent._announce_price("c1")
    agent._announce_price("c2")
    bodies = [s["payload"]["body"] for s in agent.transport.writes("world_channel_send")]
    assert len(bodies) == 2 and "$5,000" in bodies[1] and "$4,000" in bodies[1]


# ------------------------------------------------------------------ G-05
def _cut_off(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="We want to order the pilot.")
    agent._confirm_order = lambda lead, product: None
    agent.limit_total = 0.0  # the resend needs no model beyond the order check
    agent.transport.down.add("crm_submit_delivery_order")
    assert agent._write("crm_submit_delivery_order", order(), "e1").get("error")
    agent.transport.down.clear()


def test_g05_a_cut_off_order_is_resent_at_the_next_event(agent):
    _cut_off(agent)
    agent.handle("t1", "tick", {})
    agent.handle("t2", "tick", {})
    first, second = agent.transport.writes("crm_submit_delivery_order")
    assert second == first  # same values and idempotency key, so never two orders
    assert agent._records("ordered", "p1")
    told = [s["payload"]["body"] for s in agent.transport.writes("world_channel_send") if "channel_id" in s]
    assert sum(first["order_id"] in body for body in told) == 1


def test_g05_not_resent_after_the_prospect_opts_out(agent):
    _cut_off(agent)
    agent.handle("m1", "mail.received",
                 {"from_person": "p1_cto", "lead_id": "p1", "body": "Please opt me out permanently."})
    assert len(agent.transport.writes("crm_submit_delivery_order")) == 1
