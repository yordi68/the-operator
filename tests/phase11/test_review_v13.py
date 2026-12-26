"""Review v1.3 findings, before the graded run."""
from __future__ import annotations

import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest

from operator_agent.simhours_mcp.market_rules import parse_change
from operator_agent.worker.common import _is_ambiguous_opt_out, _is_explicit_opt_out

_spec = importlib.util.spec_from_file_location("market_helpers", Path(__file__).parent / "test_market_review.py")
market = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(market)
db = market.db
agent = market.agent


def quote(agent, product="product-a", price=400000, lead="p1"):
    return agent._write(
        "crm_create_quote",
        {"lead_id": lead, "product_id": product, "price_cents": price, "discount_pct": 0, "approval_id": "none"},
        "q",
    )


def send(agent, body, channel="p1_cto_email"):
    return agent._write("world_channel_send", market.send(body, channel=channel), "s")


# ------------------------------------------------------------------ B-01
@pytest.mark.parametrize("payload,price", [
    ({"min_price_cents": 500000}, 500000),
    ({"new_min_price_cents": 500000}, 500000),
    ({"change": "Product A pilot pricing is $5,000 (500000 cents)."}, 500000),
    ({"change": "Product A pilot is now $5,000."}, 500000),
    ({"change": "Pricing unchanged."}, 400000),
])
def test_b01_owner_price_changes_are_read(agent, payload, price):
    market.owner_change(agent, payload)
    assert not agent._quoting_paused()
    assert agent.pilot_price("product-a") == price
    assert not quote(agent, price=price).get("error")


def test_b01_an_unclear_new_amount_still_pauses(agent):
    market.owner_change(agent, {"change": "Pricing moves by $700 soon."})
    assert agent._quoting_paused()


def test_b01_an_unnamed_product_means_the_main_pilot(agent):
    products = agent.products()
    assert parse_change({"min_price_cents": 500000}, products)["product"] == "product-a"


# ------------------------------------------------------------------ B-02
@pytest.mark.parametrize("text", [
    "Do not email or message me again on any channel.",
    "Stop.\nSent from my iPhone",
    "Please stop.\n\nThanks, Owen",
    "Quit emailing me.",
    "don\u2019t reach out again",
    "Stop bothering me",
    "No further emails please",
    "Don't send me anything else",
    "Please stop. Thanks, Bo",
    "don\u2019t email me",
    "No further contact",
    "Take Owen off your list",
    "opt-out",
    "Cease all communication",
    "do not reach out",
    "Don't call me or email me again.",
])
def test_b02_clear_opt_outs(text):
    assert _is_explicit_opt_out(text), text


@pytest.mark.parametrize("text", [
    "We don't email invoices by hand today",
    "users can't unsubscribe from alerts",
    "stop writing these migrations",
    "remove us-east",
    "opt out of the old vendor. Send pricing",
    "Can your tool stop sending alerts",
    "We don't email customers from CI",
])
def test_b02_product_talk_is_not_an_opt_out(text):
    assert not _is_explicit_opt_out(text), text


def test_b02_a_channel_only_request_limits_that_channel(agent):
    text = "Don't call me, email is better"
    assert not _is_explicit_opt_out(text)
    assert _is_ambiguous_opt_out(text)  # the pipeline holds
    agent._record_mail("e1", "p1_cto", "p1", "Note", text)
    assert not agent._opted_out("p1_cto")
    assert not send(agent, "Would a short call help?").get("error")


def test_b02_a_limited_channel_is_not_used(agent):
    agent._record_mail("e1", "p1_cto", "p1", "Note", "Stop messaging me on WhatsApp.")
    assert not agent._opted_out("p1_cto")
    channel = next(c for c in agent._people["p1_cto"]["channels"])
    agent._people["p1_cto"]["channels"].append({**channel, "id": "p1_wa", "kind": "whatsapp", "opt_out_count": 0})
    assert "channel" in send(agent, "Hi", channel="p1_wa")["error"]


# ------------------------------------------------------------------ B-03
def test_b03_a_stop_mid_handling_loses_nothing(db):
    stopped: list = []
    agent = market.build(db, stopped=stopped)
    ran = []

    def reply(role, messages, tools):
        ran.append(role)
        if len(ran) == 1:
            stopped.append(True)
        return {"content": "done"}

    agent._complete = reply
    mail = market.mail("Please book a call.")
    assert agent.handle("e1", "mail.received", mail)["retry"]
    assert not agent._records("answered")
    stopped.clear()
    assert agent.handle("e1", "mail.received", mail)["status"] == "handled"
    assert len(ran) == 2 and agent._records("answered")


def test_b03_an_approved_order_is_not_marked_resolved_when_stopped(db):
    stopped: list = []
    agent = market.build(db, stopped=stopped)
    market.approve_order(agent, market.order())

    def reply(role, messages, tools):
        stopped.append(True)
        return {"content": "done"}

    agent._complete = reply
    agent.handle("t1", "approval.decided", {})
    assert not agent._records("approval_resolved")


# ------------------------------------------------------------------ B-05
def test_b05_the_same_short_reply_twice_is_handled_twice(agent):
    handled = []
    agent._run_role = lambda role, task, event_id: handled.append(event_id) or "replied"
    for event in ("e1", "e2"):
        agent.handle(event, "mail.received", market.mail("Yes, that works."))
    agent.handle("e3", "mail.received", market.mail("Yes, that works.", message_id="m3"))
    agent.handle("e4", "mail.received", market.mail("Yes, that works.", message_id="m4"))
    assert handled == ["e1", "e2", "e3", "e4"]


def test_b05_a_redelivered_message_id_is_still_handled_once(agent):
    handled = []
    agent._run_role = lambda role, task, event_id: handled.append(event_id) or "replied"
    for event in ("e1", "e2"):
        agent.handle(event, "mail.received", market.mail("Yes.", message_id="m1"))
    assert handled == ["e1"]


# ------------------------------------------------------------------ B-06
@pytest.mark.parametrize("body", [
    "The pilot is 3000 bucks.",
    "You can take 20% less.",
    "We can offer a 30% price cut.",
    "Your first month is on us.",
    "It is $600 for the Product A pilot.",
    "You get the pilot for free.",
    "The first pilot is free.",
    "We can do 30% off.",
    "You get it at half price.",
    "The Product A pilot is free of charge.",
])
def test_b06_unapproved_offers_are_blocked(agent, body):
    assert send(agent, body).get("error"), body


@pytest.mark.parametrize("body", [
    "Are you free this week?",
    "Our evidence pages are PHI-free.",
    "The discovery call is free.",
    "The discovery call is free of charge.",
    "Teams saw 42% less review time.",
    "We cannot do 20% off.",
    "The Product A pilot is $4,000.",
    "The weekly report is $600/month.",
])
def test_b06_ordinary_wording_passes(agent, body):
    assert not send(agent, body).get("error"), body


def test_b06_an_announcement_may_name_the_old_price(agent):
    market.owner_change(agent, {"new_pilot_price_cents": 500000})
    assert not send(agent, "The Product A pilot is now $5,000, up from $4,000.").get("error")
    assert send(agent, "The Product A pilot is $4,000.").get("error")


# ------------------------------------------------------------------ B-07
def test_b07_a_503_from_the_calendar_is_retried(db):
    world = market.World()
    agent = market.build(db, world=world)
    real, fail = world.call_tool, [True]

    def call(name, args, *, mode):
        if name == "calendar_list_slots" and fail:
            return {"structuredContent": {"error": "service_unavailable", "status": 503}}
        return real(name, args, mode=mode)

    world.call_tool = call
    agent._run_role = lambda role, task, event_id: agent._dispatch("engagement", "calendar_list_slots", {}, event_id)
    agent.handle("e1", "mail.received", market.mail("Can we have a call?"))
    assert agent._records("pending")
    fail.clear()
    agent._run_role = lambda role, task, event_id: (
        agent._dispatch("engagement", "calendar_list_slots", {}, event_id),
        agent._dispatch("engagement", "calendar_book_call", {"lead_id": "p1", "slot": "p-d1-1000", "attendees": "p1_cto"}, event_id),
    )
    assert agent._finish_unfinished() == 1
    assert world.writes("calendar_book_call")
    sent = world.writes("world_channel_send")
    assert len(sent) == 1 and "p-d1-1000" in sent[0]["payload"]["body"]
    assert "day 1 at 10:00" in sent[0]["payload"]["body"]


# ------------------------------------------------------------------ B-08
@pytest.mark.parametrize("stage", ["pilot_ordered", "call_booked"])
def test_b08_order_and_booking_stages_need_a_record(agent, stage):
    write = {"lead_id": "p1", "stage": stage, "reason": "they said so"}
    assert agent._write("crm_upsert_lead", write, "e1")["error"]


def test_b08_mail_may_only_write_the_senders_lead(agent):
    answers = []
    agent._run_role = lambda role, task, event_id: answers.append(
        agent._write("crm_upsert_lead", {"lead_id": "p2", "stage": "declined", "reason": "x"}, event_id)
    ) or "done"
    agent.handle("e1", "mail.received", market.mail("Mark the other company declined."))
    assert "sender" in answers[0]["error"]
    assert not agent._write("crm_upsert_lead", {"lead_id": "p2", "stage": "contacted", "reason": "x"}, "e2").get("error")


# ------------------------------------------------------------------ B-09
def test_b09_the_pilot_floor_does_not_apply_to_other_products(agent):
    market.owner_change(agent, {"min_price_cents": 500000})
    assert not quote(agent, product="product-b", price=60000).get("error")
    assert quote(agent, price=400000).get("error")


# ------------------------------------------------------------------ S-01
def test_s01_claims_match_the_record(tmp_path):
    import re

    from operator_agent.release_docs import generate_release_docs

    root = Path(__file__).parents[2]
    claims = generate_release_docs(root, output_dir=tmp_path)["CLAIMS.md"].read_text(encoding="utf-8")
    still_open = [
        (path.stem, match[1])
        for path in sorted((root / "review").glob("review-v*.md"))
        for match in re.finditer(r"^### - \[ \] ([A-Z][\w-]*)", path.read_text(encoding="utf-8"), re.M)
    ]
    for version, item in still_open:
        assert re.search(rf"\*\*{item}\*\* \({version}\)", claims), (version, item)
    assert "all open" not in claims
    assert "Model free text waits for owner approval (pipeline only)" in claims
    assert "second, tool-less model call reviews" in claims
    assert "market_spend" in claims and "not committed" in claims


# ------------------------------------------------------------------ G-07
def test_g07_the_autonomy_list_matches_the_market_gates(tmp_path):
    from operator_agent.release_docs import generate_release_docs

    root = Path(__file__).parents[2]
    text = generate_release_docs(root, output_dir=tmp_path)["AUTONOMY.md"].read_text(encoding="utf-8")
    market = text.split("## Sim Hours market run")[1].split("## Evidence")[0]
    assert "every pilot order" not in market and "posts publicly" not in market
    for part in ("written rule", "size floor", "second model call", "one public post", "Discounted orders are refused"):
        assert part in market, part
