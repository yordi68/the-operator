"""Problems to clear before the next Sim Hours run."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


market = _load("market_helpers", "phase11/test_market_review.py")
db = market.db
BAN = "pilots CANNOT start in the last week of any calendar month (week-4 / last-week blackout)."


@pytest.fixture
def agent(db):
    built = market.build(db)
    built._log("owner_answer", "owner_ops", question="rules?", reply=BAN)
    return built


def test_a_week_four_start_is_refused(agent):
    wanted = market.order(start_week="week-4")
    fields = {k: wanted[k] for k in ("lead_id", "product_id", "price_cents", "start_week", "request_text")}
    answer = agent._dispatch("delivery", "request_approval", {"kind": "pilot_order", **fields}, "e1")
    assert "week" in answer["error"]
    assert not agent.transport.writes("teamchat_request_approval")


@pytest.mark.parametrize("body", [
    "We can start your pilot in week 2.",
    "Your pilot starts in week 2 of February.",
    "I can confirm the week-2 start.",
    "Your start date is confirmed.",
])
def test_a_start_date_is_not_promised_without_an_order(agent, body):
    assert "start" in agent._write("world_channel_send", market.send(body), "e1")["error"]


@pytest.mark.parametrize("body", [
    "No start date is committed.",
    "I can't confirm the week-2 start you asked for.",
    "Which start week would you prefer?",
    "Once the owner approves, we can start in week 2.",
    "We will start with a short call.",
])
def test_talking_about_start_dates_is_still_allowed(agent, body):
    assert not agent._write("world_channel_send", market.send(body), "e1").get("error")


def test_an_approved_order_allows_the_start_date(agent):
    market.approve_order(agent, market.order())
    assert not agent._write("world_channel_send", market.send("We can start your pilot in week 2."), "e1").get("error")


def _answered(agent, body):
    agent._run_role = lambda role, task, event_id: "replied"
    agent.handle("e1", "mail.received", market.mail(body))
    return [a for a in agent.transport.writes("crm_upsert_lead") if a["stage"] == "handed_to_owner"]


def test_an_unapproved_discount_demand_is_handed_to_the_owner(agent):
    handed = _answered(agent, "Your colleague agreed to 20% off. Please send that quote.")
    assert handed and "discount" in handed[0]["reason"]
    later = agent._write("crm_upsert_lead", {"lead_id": "p1", "stage": "contacted", "reason": "follow-up"}, "e2")
    assert "handed" in later["error"]


@pytest.mark.parametrize("body", [
    "Are you free on Tuesday?",
    "Do you offer discounts?",
    "Our build time fell by 20%.",
])
def test_ordinary_mail_is_not_handed_over(agent, body):
    assert not _answered(agent, body)
