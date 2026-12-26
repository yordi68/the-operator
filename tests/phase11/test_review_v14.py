"""C-01 to C-04 from review v1.4."""
from __future__ import annotations

import pytest

from operator_agent.worker.common import _is_explicit_opt_out
from tests.phase11.test_market_review import agent, db, mail, owner_change, send  # noqa: F401


@pytest.mark.parametrize("text", [
    "From Monday the pilot costs $5,000.",
    "We are raising the Product A pilot to $5,000.",
])
def test_c01_these_set_the_new_price(agent, text):
    owner_change(agent, {"change": text})
    assert not agent._quoting_paused()
    assert agent.pilot_price("product-a") == 500000


def test_c01_a_ban_on_price_cuts_does_not_pause_quoting(agent):
    owner_change(agent, {"change": "Do not lower prices or offer discounts"})
    assert not agent._quoting_paused()
    assert agent.pilot_price("product-a") == 400000


@pytest.mark.parametrize("body", [
    "The Product A pilot is $4,000. The weekly report is $600/month.",
    "The pilot is $4,000, and the weekly report is $600 per month.",
])
def test_c02_a_two_product_quote_passes(agent, body):
    assert not agent._write("world_channel_send", send(body), "e1").get("error")


@pytest.mark.parametrize("body", [
    "The pilot is $600, and the weekly report is $600 per month.",
    "The pilot is $4,000, and the weekly report is $4,000 per month.",
    "The Product A pilot is $4,000. The weekly report is $900/month.",
    "The weekly report is $600/month. The pilot is $600.",
])
def test_c02_a_wrong_amount_for_either_product_is_refused(agent, body):
    assert "amounts" in agent._write("world_channel_send", send(body), "e1")["error"]


def _booked(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="Can we book a call?")
    agent._log("booked", "p1", slot="p-d1-1000")


def test_c03_day_and_time_count_as_already_told(agent):
    _booked(agent)
    assert not agent._write("world_channel_send", send("You are booked for day 1 at 10:00."), "e1").get("error")
    agent._confirm_bookings("e2")
    assert len(agent.transport.writes("world_channel_send")) == 1


def test_c03_a_refused_confirmation_is_not_retried_forever(agent):
    _booked(agent)
    reviews = []
    agent._verify = lambda text, person: reviews.append(text) or "refused"
    for n in range(8):
        agent._confirm_bookings(f"tick-{n}")
    assert len(reviews) == 3


def test_c04_no_further_messages_is_an_opt_out():
    assert _is_explicit_opt_out("Please don't send any further messages.")
