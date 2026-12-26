"""What graded run four (85) showed: an approved order refused on wording, confirmations never sent."""
from __future__ import annotations

import pytest

from operator_agent.simhours_mcp.market_rules import normal_start_week
from tests.phase11.test_market_review import agent, db, order, send  # noqa: F401


# ------------------------------------------------------------------ G-08
@pytest.mark.parametrize("written,plain", [
    ("week-2", "week-2"), ("week 2", "week-2"), ("week-2 Feb 2027", "week-2"),
    ("2027-W06", "week-2"), ("2027-02-08", "week-2"), ("2027-02-25", "week-4"),
    ("last week of February", "last week of February"), ("2027-W99", "2027-W99"),
])
def test_g08_start_week_is_written_one_way(written, plain):
    assert normal_start_week(written) == plain


def _asked(agent):
    agent._confirm_order = lambda lead, product: None
    agent._log("inbound", "p1_cto", lead_id="p1", body="We want to order the pilot for week 2.")
    agent._log("answered", "p1_cto", inbound=agent._records("inbound", "p1_cto")[-1]["row"])


def test_g08_the_order_goes_out_with_the_plain_week(agent):
    _asked(agent)
    agent._write("crm_submit_delivery_order", order(start_week="week-2 Feb 2027"), "e1")
    [sent] = agent.transport.writes("crm_submit_delivery_order")
    assert sent["start_week"] == "week-2"


# ------------------------------------------------------------------ G-09
def _exception_approved(agent):
    _asked(agent)
    agent._log("owner_change", "owner", payload={}, size=1000)
    agent._request_approval({"kind": "size_exception", "lead_id": "p1"}, "e1")
    agent.transport.decide("approved")


def test_g09_an_approved_exception_covers_the_order_it_named(agent):
    _exception_approved(agent)
    assert agent._request_approval({**order(), "kind": "pilot_order"}, "e1")["status"] == "already approved"
    done = agent._write("crm_submit_delivery_order", order(), "e2")
    assert not done.get("error"), done
    [sent] = agent.transport.writes("crm_submit_delivery_order")
    assert sent["approval_id"]


def test_g09_no_cover_at_another_price_or_without_being_asked(agent):
    _exception_approved(agent)
    agent._confirm_order = lambda lead, product: "nobody asked"
    assert agent._write("crm_submit_delivery_order", order(), "e2").get("error")
    agent._confirm_order = lambda lead, product: None
    agent._log("owner_change", "owner", payload={}, price=500000, product="product-a", size=1000)
    assert agent._write("crm_submit_delivery_order", order(price_cents=500000), "e3").get("error")
    assert not agent.transport.writes("crm_submit_delivery_order")


# ------------------------------------------------------------------ G-10
def test_g10_the_reviewer_is_told_what_the_owner_approved_and_what_was_ordered(agent):
    _exception_approved(agent)
    agent._write("crm_submit_delivery_order", order(), "e2")
    facts = agent._facts("p1_cto")
    assert "owner approved in writing" in facts and "$4,000" in facts and "week-2" in facts


# ------------------------------------------------------------------ G-11
def test_g11_an_order_is_confirmed_once_even_when_the_reviewer_refuses(agent):
    _asked(agent)
    agent.limit_total = 0.0
    agent._verdict = lambda prompt: "refused"
    agent._write("crm_submit_delivery_order", order(), "e1")
    agent.handle("t1", "tick", {})
    agent.handle("t2", "tick", {})
    [order_id] = [r["order_id"] for r in agent._records("ordered", "p1")]
    told = [s for s in agent.transport.writes("world_channel_send") if order_id in s["payload"]["body"]]
    assert len(told) == 1


def test_g11_no_second_confirmation_after_the_model_sent_one(agent):
    _asked(agent)
    agent.limit_total = 0.0
    agent._verdict = lambda prompt: None
    agent._write("crm_submit_delivery_order", order(), "e1")
    agent._write("world_channel_send", send("Your pilot order has been submitted."), "e1")
    agent.handle("t1", "tick", {})
    sends = agent.transport.writes("world_channel_send")
    assert [s["channel_id"] for s in sends].count("p1_cto_email") == 1
