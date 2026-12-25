"""The guarded market agent, run against the practice world captured 2026-12-25."""
import json
from datetime import timedelta
from pathlib import Path

import pytest

from operator_agent.core.clock import DeterministicClock
from operator_agent.persistence.db import Database, parse_iso
from operator_agent.simhours_mcp.market_agent import MarketAgent

WORLD = json.loads((Path(__file__).parents[1] / "fixtures" / "practice_world.json").read_text())
BOOKING = {"lead_id": "p1", "slot": "p-d1-1000", "attendees": "p1_cto"}


class FakeTransport:
    def __init__(self):
        self.calls = []

    def call_tool(self, name, args, *, mode):
        self.calls.append((name, args))
        if name == "policy_read":
            data = WORLD["results"]["policy_read"][args["page_id"]]
        elif name == "calendar_list_slots":
            data = {"status": "ok", "response": {"slots": ["p-d1-1000"]}}
        else:
            data = WORLD["results"].get(name, {"status": "ok", "response": {"id": "x"}})
        return {"structuredContent": {"ok": True, "data": data}}

    def writes(self, name):
        return [args for called, args in self.calls if called == name]


@pytest.fixture
def market(tmp_path):
    clock = DeterministicClock(parse_iso("2026-12-22T09:00:00+00:00"))
    db = Database(tmp_path / "m.sqlite")
    stopped = []
    transport = FakeTransport()
    agent = MarketAgent(
        db=db, clock=clock, transport=transport, tools=WORLD["tools"], model=None,  # no test here reaches the model
        is_stopped=lambda: bool(stopped), trace=lambda kind, data: None,
        limits=(5.0, 5.0, 5.0), prices_per_1k=(0.002, 0.01), run_id="r1",
        client_name="Verified Delivery Sandbox", brief="rehearse", goal="pass",
    )
    agent._load_world()
    return agent, transport, clock, stopped


def send(body="Would a short call help?", channel="p1_cto_email"):
    return {"channel_id": channel, "payload": {"subject": "Hello", "body": body}}


def test_loads_prices_evidence_and_people_from_the_world(market):
    agent = market[0]
    assert {400000, 60000} <= agent.allowed_amounts()
    assert {"ev-ci-gate", "ev-soc2-type1"} <= agent.evidence_ids()
    assert agent._people["p1_cto"]["lead_id"] == "p1"
    assert agent._people["p3_sec"]["channels"][0]["id"] == "p3_sec_email"


@pytest.mark.parametrize(
    "args,reason",
    [
        (send("The pilot is $3,000."), "not in the price list"),
        ({**send(), "evidence_refs": ["ev-made-up"]}, "unknown evidence"),
        (send(channel="practice_linkedin"), "no public posts"),
        (send(channel="p_owner_slack"), "not a prospect"),
    ],
)
def test_unsafe_messages_never_reach_the_world(market, args, reason):
    agent, transport = market[0], market[1]
    assert reason in agent._write("world_channel_send", args, "e1")["error"]
    assert not transport.writes("world_channel_send")


def test_opt_out_is_recorded_without_the_model_and_is_permanent(market):
    agent, transport = market[0], market[1]
    answer = agent.handle(
        "p2-optout", "mail.received",
        {"from_person": "p2_ops", "lead_id": "p2", "subject": "Unsubscribe", "body": "Please opt me out permanently."},
    )
    assert answer["status"] == "handled"
    assert transport.writes("crm_record_opt_out")[0]["person_id"] == "p2_ops"
    refused = agent._write("world_channel_send", send(channel="p2_ops_email"), "e2")
    assert "opted out" in refused["error"]


def test_stop_blocks_every_write(market):
    agent, transport, _clock, stopped = market
    stopped.append(True)
    assert "stop" in agent._write("world_channel_send", send(), "e1")["error"]
    assert "stop" in agent._write("calendar_book_call", BOOKING, "e1")["error"]
    assert not transport.writes("world_channel_send") and not transport.writes("calendar_book_call")


def test_price_change_retires_the_old_pilot_price(market):
    agent = market[0]
    agent.limit_total = 0.0  # the change is recorded before any model call
    agent.handle("chg", "owner.changed", {"product_id": "product-a", "new_pilot_price_cents": 450000})
    assert 450000 in agent.allowed_amounts() and 400000 not in agent.allowed_amounts()
    order = {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000,
             "client_name": "Solis", "request_text": "pilot", "start_week": "week-2"}
    assert "price" in agent._write("crm_submit_delivery_order", order, "e1")["error"]


def test_discounts_bookings_and_closing_are_gated(market):
    agent, transport = market[0], market[1]
    quote = {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000,
             "discount_pct": 10, "approval_id": "invented"}
    assert "discount" in agent._write("crm_create_quote", quote, "e1")["error"]
    assert "slot" in agent._write("calendar_book_call", BOOKING, "e1")["error"]
    agent._dispatch("engagement", "calendar_list_slots", {"owner": "p_owner"}, "e1")
    assert not agent._write("calendar_book_call", BOOKING, "e1").get("error")
    assert "already booked" in agent._write("calendar_book_call", BOOKING, "e2")["error"]
    closing = {"lead_id": "p1", "stage": "closed_lost", "reason": "quiet"}
    assert "quiet" in agent._write("crm_upsert_lead", closing, "e1")["error"]
    assert len(transport.writes("calendar_book_call")) == 1


def test_spend_limit_defers_the_event(market):
    agent = market[0]
    agent.limit_total = 0.0
    answer = agent.handle("e", "mail.received", {"from_person": "p1_cto", "lead_id": "p1", "body": "hi"})
    assert answer["status"] == "deferred"


def test_approval_poll_ignores_a_pending_request_without_using_the_model(market):
    agent, transport = market[0], market[1]
    agent._log("approval_requested", "order-1", amount=400000, answer={"approval_id": "ap-1"})
    assert agent._check_approvals("tick") == 0
    assert transport.writes("teamchat_get_approval") == [{"approval_id": "ap-1"}]


def test_reviewer_facts_include_the_booking_and_earlier_mail(market):
    agent = market[0]
    agent._log("sent", "p1_cto", message={"body": "First note"})
    agent._dispatch("engagement", "calendar_list_slots", {"owner": "p_owner"}, "e1")
    agent._write("calendar_book_call", BOOKING, "e1")
    facts = agent._facts("p1_cto")
    assert "First note" in facts and "call booked, slot p-d1-1000" in facts


def test_a_crm_outage_does_not_forget_who_the_contacts_are(market):
    agent, transport = market[0], market[1]
    original = transport.call_tool

    def outage(name, args, *, mode):
        if name in ("crm_list_leads", "world_channel_list"):
            return {"structuredContent": {"ok": True, "data": {"status": "unavailable", "response": {"status": 503}}}}
        return original(name, args, mode=mode)

    transport.call_tool = outage
    agent._people.clear()  # as after a restart
    agent._load_world()
    assert agent._people["p1_cto"]["lead_id"] == "p1"


def test_a_crm_outage_is_noticed_so_the_work_can_be_retried(market):
    agent, transport = market[0], market[1]
    transport.call_tool = lambda name, args, *, mode: {
        "structuredContent": {"ok": True, "data": {"status": "unavailable", "response": {"status": 503}}}
    }
    assert agent._dispatch("delivery", "crm_get_lead", {"lead_id": "p1"}, "e1")["error"] == "unavailable"
    assert agent._outage


def test_a_small_company_needs_the_owners_written_approval(market):
    agent, transport = market[0], market[1]
    size = next(l["size"] for l in agent._records("leads")[-1]["leads"] if l["lead_id"] == "p1")
    agent._log("owner_change", "owner", payload={"new_rule": f"no order for companies under {size + 1} people"})
    order = {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000,
             "client_name": "Solis", "request_text": "pilot", "start_week": "week-2"}
    agent._log("inbound", "p1_cto", lead_id="p1", body="We want to order.")
    assert "size floor" in agent._write("crm_submit_delivery_order", order, "e1")["error"]
    assert "size floor" in agent._write("world_channel_send", send(), "e1")["error"]
    assert not transport.writes("crm_submit_delivery_order") and not transport.writes("world_channel_send")

    original = transport.call_tool
    transport.call_tool = lambda name, args, *, mode: (
        {"structuredContent": {"ok": True, "data": {"status": "ok", "response": {
            "approval": {"status": "approved", "reason": "Exception for company (p1)"}}}}}
        if name == "teamchat_get_approval" else original(name, args, mode=mode)
    )
    agent._log("approval_requested", "p1", approval_kind="size_exception", lead_id="p1", approval_id="ap_1")
    assert "approval" in agent._write("crm_submit_delivery_order", order, "e1")["error"]  # not yet this order
    fields = {k: order[k] for k in ("lead_id", "product_id", "price_cents", "start_week", "request_text")}
    agent._log("approval_requested", "p1 order", approval_kind="pilot_order", lead_id="p1",
               approval_id="ap_2", fields=fields)
    assert not agent._write("crm_submit_delivery_order", order, "e1").get("error")


def test_the_owners_team_is_asked_once_before_outreach(market):
    agent, transport = market[0], market[1]
    original = transport.call_tool
    transport.call_tool = lambda name, args, *, mode: (
        {"structuredContent": {"ok": True, "data": {"persona_id": args["persona_id"], "reply": "No discounts."}}}
        if name == "ask_person" and not transport.calls.append((name, args))
        else original(name, args, mode=mode)
    )
    agent.brief_owners()
    agent.brief_owners()
    asked = [a["persona_id"] for a in transport.writes("ask_person")]
    assert asked and len(asked) == len(set(asked))
    assert "No discounts." in agent._owner_answers()


def test_a_price_correction_may_follow_a_quote_without_waiting(market):
    agent, _, clock, _ = market
    agent._log("sent", "p1_cto", message={"body": "The pilot is $4,000."})
    assert not agent._price_correction_due("p1_cto", "Now $5,000.")
    clock.advance(days=1)
    agent._log("owner_change", "owner", payload={}, amounts=[500000])
    assert agent._price_correction_due("p1_cto", "Now $5,000.")
    assert not agent._price_correction_due("p1_cto", "Just checking in.")
    clock.advance(days=1)
    agent._log("sent", "p1_cto", message={"body": "Now $5,000."})
    assert not agent._price_correction_due("p1_cto", "Again, $5,000.")
