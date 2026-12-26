"""F-02 and F-03, found in the three-lead sandbox run (review v1.3)."""
from __future__ import annotations

from tests.phase11.test_market_review import agent, approve_order, db, order  # noqa: F401


# ------------------------------------------------------------------ F-02
def test_f02_a_reworded_request_reuses_the_first_one(agent):
    ask = {**order(), "kind": "pilot_order", "why": "asked"}
    agent._log("inbound", "p1_cto", lead_id="p1", body="Pilot please")
    _require_approval(agent)
    first = agent._request_approval(ask, "e1")
    second = agent._request_approval({**ask, "request_text": "Please approve this pilot"}, "e2")
    assert second["approval_id"] == first["approval_id"]
    assert second["fields"]["request_text"] == ask["request_text"]
    assert len(agent.transport.writes("teamchat_request_approval")) == 1


# ------------------------------------------------------------------ F-03
def _require_approval(agent):
    agent._log("owner_answer", "owner", question="approvals?",
               reply="Every pilot order needs my written approval.")


def _asked(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="We want to order the pilot.")
    agent._confirm_order = lambda lead, product: None  # the reviewer agrees


def test_f03_an_ordinary_order_needs_no_approval(agent):
    _asked(agent)
    assert not agent._write("crm_submit_delivery_order", order(), "e1").get("error")
    assert agent.transport.writes("crm_submit_delivery_order")


def test_f03_no_request_is_sent_for_an_ordinary_order(agent):
    _asked(agent)
    answer = agent._request_approval({**order(), "kind": "pilot_order"}, "e1")
    assert answer["status"] == "not needed"
    assert not agent.transport.writes("teamchat_request_approval")


def test_f03_an_owner_rule_still_requires_approval(agent):
    _asked(agent)
    _require_approval(agent)
    assert "approval" in agent._write("crm_submit_delivery_order", order(), "e1")["error"]
    approve_order(agent, order())
    assert not agent._write("crm_submit_delivery_order", order(), "e1").get("error")


def test_f03_the_brief_rules_for_discounts_and_small_companies_are_not_a_rule_for_every_order(agent):
    agent._pages["rules"] = (
        "ANY discount above 0% requires written approval. Any company under 10 people needs written "
        "approval before submitting a pilot order. Route exceptions to #owner-approvals. "
        "An order at the price in force does not need my approval."
    )
    assert not agent._order_needs_approval()
    for rule in ("Get my approval before submitting any order.", "Orders require owner sign-off."):
        agent._pages["rules"] = rule
        assert agent._order_needs_approval(), rule


def test_f03_no_order_when_the_reviewer_sees_no_request(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="What would a pilot cost?")
    agent._confirm_order = lambda lead, product: "they asked for a price only"
    assert "price only" in agent._write("crm_submit_delivery_order", order(), "e1")["error"]
    assert not agent.transport.writes("crm_submit_delivery_order")
