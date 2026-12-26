"""F-02 and F-03, found in the three-lead sandbox run (review v1.3)."""
from __future__ import annotations

from tests.phase11.test_market_review import agent, approve_order, build, db, order  # noqa: F401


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


# ------------------------------------------------------------------ F-04
def _replies(agent, text):
    original = agent.transport.call_tool

    def call_tool(name, args, *, mode):
        if name != "ask_person":
            return original(name, args, mode=mode)
        agent.transport.calls.append((name, args))
        return {"structuredContent": {"ok": True, "data": {"reply": text}}}

    agent.transport.call_tool = call_tool


def _asked_people(agent):
    agent.brief_owners()
    agent.brief_owners()
    return [(a["persona_id"], a["question"]) for a in agent.transport.writes("ask_person")]


def test_f04_an_answer_with_no_rule_gets_the_suggested_question(agent):
    _replies(agent, "All rules are written in the Owner Brief.")
    asked = _asked_people(agent)
    assert asked[1] == ("p_owner", "What mechanics does this rehearsal test?")
    assert len(asked) == 2 and {person for person, _ in asked} == {"p_owner"}  # never a prospect


def test_f04_an_answer_with_a_rule_needs_no_second_question(agent):
    _replies(agent, "Any discount needs my written approval.")
    assert len(_asked_people(agent)) == 1


# ------------------------------------------------------------------ F-05 (diagnosis only)
def test_f05_channel_metrics_are_recorded_and_never_break_an_event(agent):
    agent.limit_total = 0.0  # no model
    agent.handle("e1", "mail.received", {"from_person": "p2_ops", "lead_id": "p2", "body": "Please opt me out."})
    assert agent.transport.writes("world_channel_metrics") == [{}]
    assert agent._records("metrics")[-1]["subject"] == "e1"
    agent.transport.down.add("world_channel_metrics")
    done = agent.handle("e2", "mail.received", {"from_person": "p2_ops", "lead_id": "p2", "body": "Stop."})
    assert done["status"] == "handled"


# ------------------------------------------------------------------ F-05
def _posts(agent):
    return [a for a in agent.transport.writes("world_channel_send") if a["channel_id"] == "practice_linkedin"]


def test_f05_one_public_post_quoting_evidence_word_for_word(agent):
    agent._publish_post("k")
    agent._publish_post("k2")
    [post] = _posts(agent)
    body = post["payload"]["body"]
    [evidence_id] = post["evidence_refs"]
    claim = next(l for l in agent._page("evidence").splitlines() if evidence_id in l).split(":", 1)[1].strip()
    assert claim.rstrip(".") in body and evidence_id in body
    assert not agent._money_problem(body, "") and "$" not in body
    assert post["idempotency_key"] and not post.get("boost_cents")


def test_f05_no_post_while_stopped_or_when_a_rule_forbids_it(db):
    stopped = [True]
    agent = build(db, stopped=stopped)
    agent._publish_post("k")
    stopped.clear()
    agent._pages["rules"] = "Do not publish any public posts."
    agent._publish_post("k")
    assert not _posts(agent)
