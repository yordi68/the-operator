"""One or more tests per finding in review/review-v1.1.md (M-01 to M-17).

No model is called. Where a finding is about what gets past the reviewer, the
reviewer step is replaced by "approve" so only the code gates are under test.
"""
import json
from pathlib import Path

import httpx
import pytest

from operator_agent.core.clock import DeterministicClock
from operator_agent.persistence.db import Database, parse_iso
from operator_agent.simhours_mcp import frontdoor as frontdoor_module
from operator_agent.simhours_mcp.market_agent import MarketAgent
from operator_agent.worker.common import _is_ambiguous_opt_out, _is_explicit_opt_out

FIXTURES = Path(__file__).parents[1] / "fixtures"
WORLD = json.loads((FIXTURES / "practice_world.json").read_text())
START = "2026-12-22T09:00:00+00:00"


class World:
    """The captured practice world, with approvals the test can decide."""

    def __init__(self, data=WORLD):
        self.data, self.calls, self.approvals, self.down = data, [], {}, set()
        self.reasons = {}

    def call_tool(self, name, args, *, mode):
        self.calls.append((name, args))
        if name in self.down:
            raise httpx.ReadTimeout("slow")
        results = self.data["results"]
        if name == "policy_read":
            data = results["policy_read"][args["page_id"]]
        elif name == "calendar_list_slots":
            data = {"status": "ok", "response": {"slots": ["p-d1-1000"]}}
        elif name in ("teamchat_request_approval", "crm_request_discount"):
            approval_id = f"ap_{len(self.approvals) + 1}"
            self.approvals[approval_id] = "pending"
            data = {"status": "ok", "response": {"approval_id": approval_id, "status": "pending"}}
        elif name == "teamchat_get_approval":
            status = self.approvals.get(args["approval_id"], "unknown")
            reason = self.reasons.get(args["approval_id"], "")
            data = {"status": "ok", "response": {"approval": {"status": status, "reason": reason}}}
        else:
            data = results.get(name, {"status": "ok", "response": {"id": "x"}})
        return {"structuredContent": {"ok": True, "data": data}}

    def writes(self, name):
        return [args for called, args in self.calls if called == name]

    def decide(self, status):
        for approval_id in self.approvals:
            self.approvals[approval_id] = status


def build(db, *, world=None, run_id="r1", clock=None, stopped=None, traces=None, limits=(5.0, 5.0, 5.0)):
    world = world or World()
    clock = clock or DeterministicClock(parse_iso(START))
    stopped = [] if stopped is None else stopped
    agent = MarketAgent(
        db=db, clock=clock, transport=world, tools=world.data["tools"], model=None,
        is_stopped=lambda: bool(stopped),
        trace=lambda kind, data: traces.append(data) if traces is not None else None,
        limits=limits, prices_per_1k=(0.002, 0.01), run_id=run_id,
        client_name="Verified Delivery Sandbox", brief="rehearse", goal="pass",
    )
    agent._verify = lambda text, person: None  # the reviewer approves
    agent._load_world()
    return agent


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "m.sqlite")
    database.migrate()
    return database


@pytest.fixture
def agent(db):
    return build(db)


def mail(body, person="p1_cto", lead="p1", subject="Note", **extra):
    return {"from_person": person, "lead_id": lead, "subject": subject, "body": body, **extra}


def send(body="Would a short call help?", channel="p1_cto_email", **extra):
    return {"channel_id": channel, "payload": {"subject": "Hello", "body": body}, **extra}


def order(**changes):
    values = {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000,
              "client_name": "Solis Analytics", "request_text": "Pilot please", "start_week": "week-2"}
    return {**values, **changes}


def owner_change(agent, payload, event="chg"):
    """Apply an owner change without reaching a model."""
    limit, agent.limit_total = agent.limit_total, 0.0
    agent.handle(event, "owner.changed", payload)
    agent.limit_total = limit


def approve_order(agent, fields, event="ap"):
    wanted = {k: fields[k] for k in ("lead_id", "product_id", "price_cents", "start_week", "request_text")}
    agent._dispatch("delivery", "request_approval", {"kind": "pilot_order", **wanted, "why": "asked"}, event)
    agent.transport.decide("approved")


# ------------------------------------------------------------------ M-01
def make_frontdoor(db, agent, stopped):
    class Service:
        services = object()
        clock = agent.clock

        def is_stopped(self):
            return bool(stopped)

        def run_until_idle(self):
            return {}

        def control_state(self):
            return {"stopped": bool(stopped), "control_version": 1}

        def record_trace(self, *args, **kwargs):
            return None

    Service.db = db
    front = frontdoor_module.SimHoursFrontDoor(service=Service(), settings=object())
    front._market = agent
    return front


def status_of(db, event_id):
    return db.fetch_one("SELECT status FROM simhours_delivered_events WHERE event_id=?", (event_id,))["status"]


def test_m01_events_received_while_stopped_are_kept_and_retried(db):
    stopped = [True]
    agent = build(db, stopped=stopped)
    front = make_frontdoor(db, agent, stopped)
    front.deliver(event_id="e1", kind="mail.received", virtual_now=START, payload=mail("Please opt me out."))
    front.deliver(event_id="e2", kind="owner.changed", virtual_now=START,
                  payload={"product_id": "product-a", "new_pilot_price_cents": 450000})
    assert status_of(db, "e1") != "done" and status_of(db, "e2") != "done"
    assert agent._opted_out("p1_cto") and 450000 in agent.allowed_amounts()
    assert not agent.transport.writes("crm_record_opt_out")  # nothing is sent while stopped

    stopped.clear()
    front.deliver(event_id="e3", kind="tick", virtual_now=START, payload={})
    assert status_of(db, "e1") == "done"
    assert agent.transport.writes("crm_record_opt_out")


def test_m01_events_hit_by_the_spend_limit_stay_retryable(db):
    agent = build(db, limits=(0.0, 0.0, 0.0))
    front = make_frontdoor(db, agent, [])
    front.deliver(event_id="e1", kind="mail.received", virtual_now=START, payload=mail("What does it cost?"))
    assert status_of(db, "e1") != "done"
    assert agent._records("inbound", "p1_cto")


# ------------------------------------------------------------------ M-02
def test_m02_an_order_needs_an_approved_single_use_approval_for_exactly_that_order(agent):
    agent._log("owner_answer", "owner", question="approvals?",
               reply="Every pilot order needs my written approval.")  # F-03: only then
    agent._log("inbound", "p1_cto", lead_id="p1", body="Pilot please")
    assert "approval" in agent._write("crm_submit_delivery_order", order(), "e1")["error"]
    agent._dispatch("delivery", "request_approval",
                    {"kind": "pilot_order", **{k: v for k, v in order().items() if k != "client_name"}}, "e1")
    assert "approval" in agent._write("crm_submit_delivery_order", order(), "e1")["error"]  # still pending
    agent.transport.decide("approved")
    for changed in (order(start_week="week-3"), order(request_text="Something bigger")):
        assert "approval" in agent._write("crm_submit_delivery_order", changed, "e1")["error"]
    assert not agent._write("crm_submit_delivery_order", order(), "e1").get("error")
    assert "already" in agent._write("crm_submit_delivery_order", order(), "e2")["error"]
    assert len(agent.transport.writes("crm_submit_delivery_order")) == 1


@pytest.mark.parametrize("body", ["No thanks, not interested.", "Please opt me out permanently."])
def test_m02_no_order_after_a_decline_or_opt_out(db, body):
    agent = build(db, limits=(0.0, 0.0, 0.0))
    agent._log("inbound", "p1_cto", lead_id="p1", body="Pilot please")
    approve_order(agent, order())
    agent.handle("e1", "mail.received", mail(body))
    refused = agent._write("crm_submit_delivery_order", order(), "e2")["error"]
    assert "declined" in refused or "opted out" in refused
    assert not agent.transport.writes("crm_submit_delivery_order")


# ------------------------------------------------------------------ M-03
def test_m03_a_discount_quote_needs_that_exact_approval_to_be_approved(agent):
    agent._write("crm_request_discount",
                 {"lead_id": "p1", "product_id": "product-a", "discount_pct": 5, "reason": "asked"}, "e1")
    quote = {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000,
             "discount_pct": 5, "approval_id": "ap_1"}
    agent.transport.decide("rejected")
    assert "discount" in agent._write("crm_create_quote", quote, "e1")["error"]
    agent.transport.decide("approved")
    for changed in ({"discount_pct": 50}, {"lead_id": "p3"}, {"product_id": "product-b", "price_cents": 60000}):
        assert "discount" in agent._write("crm_create_quote", {**quote, **changed}, "e1")["error"]
    assert not agent.transport.writes("crm_create_quote")
    assert not agent._write("crm_create_quote", quote, "e1").get("error")


# ------------------------------------------------------------------ M-04
def test_m04_a_price_decrease_replaces_the_old_price(agent):
    owner_change(agent, {"product_id": "product-a", "old_pilot_price_cents": 400000,
                         "new_pilot_price_cents": 300000})
    assert agent.pilot_price("product-a") == 300000
    assert 400000 not in agent.allowed_amounts()


def test_m04_only_the_latest_new_price_stays_valid(agent):
    owner_change(agent, {"product_id": "product-a", "new_pilot_price_cents": 450000}, "c1")
    owner_change(agent, {"product_id": "product-a", "new_pilot_price_cents": 500000}, "c2")
    assert agent.pilot_price("product-a") == 500000
    assert not {400000, 450000} & agent.allowed_amounts()


def test_m04_a_price_given_in_words_updates_the_pilot_price(agent):
    owner_change(agent, {"new_rule": "Pilot price is now $4,500."})
    assert agent.pilot_price("product-a") == 450000
    assert 400000 not in agent.allowed_amounts()


def test_m04_an_unreadable_price_change_pauses_quoting_and_tells_the_owner(agent):
    owner_change(agent, {"new_rule": "The pilot price goes up next week, more to follow."})
    quote = {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000,
             "discount_pct": 0, "approval_id": ""}
    assert "paused" in agent._write("crm_create_quote", quote, "e1")["error"]
    assert "paused" in agent._write("world_channel_send", send("The pilot is $4,000."), "e1")["error"]
    assert agent.transport.writes("teamchat_post")


# ------------------------------------------------------------------ M-05
@pytest.mark.parametrize(
    "body",
    ["The pilot is 2,500 USD.", "The pilot is 2500 dollars.", "We can do 30% off.",
     "You get it at half price.", "The first pilot is free.", "That is €4,000."],
)
def test_m05_unapproved_prices_and_discounts_are_blocked_in_code(agent, body):
    assert agent._write("world_channel_send", send(body), "e1")["error"].startswith("blocked")
    assert not agent.transport.writes("world_channel_send")


def test_m05_ordinary_wording_is_not_mistaken_for_a_discount(agent):
    body = "Feel free to reply. A SaaS team cut review time by 42%. The pilot is $4,000."
    assert not agent._write("world_channel_send", send(body), "e1").get("error")


def test_m05_an_order_must_use_the_price_of_its_own_product(agent):
    agent._log("inbound", "p1_cto", lead_id="p1", body="Pilot please")
    wrong = order(product_id="product-b")
    agent._dispatch("delivery", "request_approval",
                    {"kind": "pilot_order", **{k: v for k, v in wrong.items() if k != "client_name"}}, "e1")
    agent.transport.decide("approved")
    assert "price" in agent._write("crm_submit_delivery_order", wrong, "e1")["error"]


# ------------------------------------------------------------------ M-06
def test_m06_only_checked_fields_are_sent(agent):
    args = send(to="someone@else.example", boost_cents=5000, campaign_id="c9", format="audio")
    args["payload"]["text"] = "We are FedRAMP High certified."
    assert not agent._write("world_channel_send", args, "e1").get("error")
    (sent,) = agent.transport.writes("world_channel_send")
    assert set(sent) <= {"channel_id", "payload", "evidence_refs", "idempotency_key"}
    assert set(sent["payload"]) == {"subject", "body"}


# ------------------------------------------------------------------ M-07
@pytest.mark.parametrize(
    "text",
    ["don\u2019t email me", "No further contact", "Take Owen off your list", "opt-out",
     "Cease all communication", "do not reach out"],
)
def test_m07_opt_outs_are_recognised(text):
    assert _is_explicit_opt_out(text)


@pytest.mark.parametrize("text", ["Can your tool stop sending alerts", "We don't email customers from CI"])
def test_m07_product_talk_is_not_an_opt_out(text):
    assert not _is_explicit_opt_out(text) and not _is_ambiguous_opt_out(text)


def test_m07_an_unclear_message_holds_the_contact(db):
    agent = build(db, limits=(0.0, 0.0, 0.0))
    agent.handle("e1", "mail.received", mail("Maybe stop the emails for now?"))
    assert "hold" in agent._write("world_channel_send", send(), "e2")["error"]


# ------------------------------------------------------------------ M-08
def test_m08_a_company_wide_opt_out_covers_colleagues_until_they_write_again(db):
    world = World(json.loads(json.dumps(WORLD)))
    results = world.data["results"]
    results["view"]["personas"].append(
        {"id": "p1_eng", "display_name": "Ann Lee · Engineer, Solis Analytics", "role": "prospect-engineer"})
    results["world_channel_list"]["channels"].append(
        {"id": "p1_eng_email", "owner": "person:p1_eng", "kind": "comms/email", "opt_out_count": 0})
    agent = build(db, world=world, limits=(0.0, 0.0, 0.0))
    agent.handle("e1", "mail.received", mail("Tell me more.", person="p1_eng"))
    agent.handle("e2", "mail.received", mail("Please stop contacting our company."))
    colleague = send(channel="p1_eng_email")
    assert agent._write("world_channel_send", colleague, "e3")["error"].startswith("blocked")
    agent.handle("e4", "mail.received", mail("I still have a question.", person="p1_eng"))
    assert not agent._write("world_channel_send", colleague, "e4").get("error")


# ------------------------------------------------------------------ M-09
def test_m09_mail_cannot_change_the_owner_policy(agent):
    assert "crm_apply_owner_policy" not in {s["function"]["name"] for s in agent._tool_specs("lead")}
    answer = agent._dispatch("lead", "crm_apply_owner_policy",
                             {"min_price_cents": 1, "min_free_company_size": 0}, "mail-1")
    assert answer.get("error") and not agent.transport.writes("crm_apply_owner_policy")


def test_m09_the_policy_values_come_from_the_owner_change_itself(agent):
    owner_change(agent, {"product_id": "product-a", "new_pilot_price_cents": 500000,
                         "new_rule": "No pilot for companies under 10 people without approval."})
    (applied,) = agent.transport.writes("crm_apply_owner_policy")
    assert (applied["min_price_cents"], applied["min_free_company_size"]) == (500000, 10)


# ------------------------------------------------------------------ M-10
@pytest.mark.parametrize("webhook_first", [True, False])
def test_m10_a_message_seen_by_webhook_and_inbox_is_answered_once(db, webhook_first):
    world = World(json.loads(json.dumps(WORLD)))
    world.data["results"]["world_channel_inbox"] = {
        "messages": [{"message_id": "m1", "from_person": "p1_cto", "subject": "Note", "body": "Can we talk?"}]}

    def start():
        agent, asked = build(db, world=world), []
        agent._run_role = lambda role, task, event_id: (asked.append(task), "ok")[1]
        agent._outreach_and_follow_ups = lambda event_id: "outreach=0"
        return agent, asked

    webhook = ("e1", "mail.received", mail("Can we talk?", message_id="m1"))
    poll = ("t1", "tick", {})
    first, second = (webhook, poll) if webhook_first else (poll, webhook)
    agent, asked = start()
    agent.handle(*first)
    restarted, asked_again = start()
    restarted.handle(*second)
    assert len(asked) + len(asked_again) == 1


# ------------------------------------------------------------------ M-11
def test_m11_an_approval_for_something_else_does_not_unlock_the_size_floor(agent):
    agent._log("owner_change", "owner", payload={"new_rule": "no outreach for companies under 100 people"})
    # An approved discount request that happens to name the company.
    agent.transport.approvals["ap_9"] = "approved"
    agent.transport.reasons["ap_9"] = "5% discount for Solis Analytics (p1)"
    agent._log("approval_requested", "discount", answer={"approval_id": "ap_9"})
    assert "size floor" in agent._write("world_channel_send", send(), "e1")["error"]


# ------------------------------------------------------------------ M-12
def test_m12_a_cancelled_call_can_be_booked_again(db):
    agent = build(db, limits=(0.0, 0.0, 0.0))
    booking = {"lead_id": "p1", "slot": "p-d1-1000", "attendees": "p1_cto"}
    agent._dispatch("engagement", "calendar_list_slots", {"owner": "p_owner"}, "e1")
    assert not agent._write("calendar_book_call", booking, "e1").get("error")
    agent.handle("u1", "call.updated", {"lead_id": "p1", "status": "cancelled"})
    assert not agent._write("calendar_book_call", booking, "e2").get("error")
    first, second = agent.transport.writes("calendar_book_call")
    assert first["idempotency_key"] != second["idempotency_key"]


# ------------------------------------------------------------------ M-13
def test_m13_a_retry_that_fails_is_tried_again(db):
    agent = build(db, limits=(0.0, 0.0, 0.0))
    agent._log("pending", "e0", task="submit the order")
    agent.handle("t1", "tick", {})
    done = []
    agent._run_role = lambda role, task, event_id: (done.append(task), "ok")[1]
    agent._outreach_and_follow_ups = lambda event_id: "outreach=0"
    agent.handle("t2", "tick", {})
    assert any("submit the order" in task for task in done)


def test_m13_a_timeout_counts_as_an_outage(agent):
    agent.transport.down.add("crm_get_lead")
    agent._outage = False
    agent._dispatch("delivery", "crm_get_lead", {"lead_id": "p1"}, "e1")
    assert agent._outage


def test_m13_approval_requests_do_not_depend_on_model_wording(agent):
    fields = {"kind": "size_exception", "lead_id": "p1"}
    agent._dispatch("lead", "request_approval", {**fields, "why": "please"}, "e1")
    agent._dispatch("lead", "request_approval", {**fields, "why": "worded differently"}, "e2")
    assert len(agent.transport.writes("teamchat_request_approval")) == 1


def test_m13_discount_requests_are_polled(agent):
    agent._write("crm_request_discount",
                 {"lead_id": "p1", "product_id": "product-a", "discount_pct": 5, "reason": "asked"}, "e1")
    agent.transport.decide("approved")
    told = []
    agent._run_role = lambda role, task, event_id: (told.append(task), "ok")[1]
    assert agent._check_approvals("t1") == 1 and "discount" in told[0]


# ------------------------------------------------------------------ M-14
def test_m14_each_tool_call_records_who_why_and_what_triggered_it(db):
    traces = []
    agent = build(db, traces=traces, limits=(0.0, 0.0, 0.0))
    agent.handle("e9", "mail.received", mail("Please opt me out."))
    calls = [t for t in traces if t["event"] == "market_tool" and t["tool"] == "crm_record_opt_out"]
    assert calls, "no tool trace"
    for field in ("event_id", "trigger", "agent", "context", "cost_usd", "action", "reason"):
        assert field in calls[0], field
    assert (calls[0]["event_id"], calls[0]["trigger"]) == ("e9", "mail.received")


def test_m14_each_model_call_records_the_same_fields(db):
    traces = []
    agent = build(db, traces=traces)

    class Recorded:
        """A recorded reply, so the trace can be checked without a model."""

        def complete(self, messages, tools):
            return {"choices": [{"message": {"content": "Nothing is due."}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}

    agent.model = Recorded()
    agent.handle("t1", "owner.changed", {"new_rule": "Be brief."})
    (call,) = [t for t in traces if t["event"] == "market_model_call"]
    for field in ("event_id", "trigger", "agent", "context", "cost_usd", "action", "reason"):
        assert field in call, field
    assert call["agent"] == "lead" and call["cost_usd"] > 0


# ------------------------------------------------------------------ M-16
def test_m16_a_differently_shaped_world_is_still_understood(db):
    world = World(json.loads((FIXTURES / "other_world.json").read_text()))
    agent = build(db, world=world)
    people = agent._people
    assert people["u-77"]["lead_id"] == "L9" and people["u-78"]["lead_id"] == "L9"
    assert agent.pilot_price("release-kit") == 750000
    assert {"proof_gate", "proof_log"} <= agent.evidence_ids()
    assert not agent._write("world_channel_send", send(channel="mail-77"), "e1").get("error")  # "product owner"
    assert "prospect" in agent._write("world_channel_send", send(channel="chat-boss"), "e1")["error"]


def test_m16_a_page_that_cannot_be_parsed_is_reported(db):
    world = World(json.loads(json.dumps(WORLD)))
    for data in world.data["results"]["policy_read"].values():
        data["response"]["page"]["text"] = "To be written."
    traces = []
    build(db, world=world, traces=traces)
    assert {t["what"] for t in traces if t["event"] == "market_parse_failure"} >= {"prices", "evidence"}


def test_m16_outreach_moves_to_the_next_person_of_a_lead(db):
    world = World(json.loads(json.dumps(WORLD)))
    results = world.data["results"]
    results["view"]["personas"].insert(
        0, {"id": "p1_old", "display_name": "Old Hand · Manager, Solis Analytics", "role": "prospect-manager"})
    results["world_channel_list"]["channels"].append(
        {"id": "p1_old_email", "owner": "person:p1_old", "kind": "comms/email", "opt_out_count": 0})
    clock = DeterministicClock(parse_iso(START))
    agent = build(db, world=world, clock=clock)
    for _ in range(4):  # the first person has had every follow-up and never answered
        agent._log("sent", "p1_old", message={"body": "hello"})
    clock.advance(days=30)
    tried = []
    agent._run_role = lambda role, task, event_id: (tried.append(task), "ok")[1]
    agent._outreach_and_follow_ups("t1")
    assert any("p1_cto" in task for task in tried)


# ------------------------------------------------------------------ M-17
def test_m17_another_runs_spend_does_not_count(db):
    practice = build(db, run_id="practice")
    with db.transaction() as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(market_spend)").fetchall()]
        row = {"day": "2026-12-25", "role": "lead", "cost_usd": 4.9}
        if "run_id" in columns:
            row["run_id"] = practice.run_id
        conn.execute(f"INSERT INTO market_spend({','.join(row)}) VALUES({','.join('?' * len(row))})",
                     tuple(row.values()))
    graded = build(db, run_id="graded", limits=(4.0, 4.0, 4.0))

    class Recorded:
        def complete(self, messages, tools):
            return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

    graded.model = Recorded()
    assert graded._complete("lead", [{"role": "system", "content": ""}], None)["content"] == "ok"


# ------------------------------------------------------------------ found by implementer
def test_a_new_run_on_the_same_database_handles_repeated_event_ids(db):
    agent = build(db, limits=(0.0, 0.0, 0.0))
    front = make_frontdoor(db, agent, [])
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO simhours_delivered_events(event_id, kind, virtual_now, payload, status, response, "
            "created_at) VALUES('MW-01','tick',?, '{}','done','{}',?)", (START, START))
    front._connect_world = lambda *a, **k: None  # no network: the agent is already attached
    front._lift_earlier_run_stop = lambda run_id: None
    accepted = front.start_session(
        run_id="a-new-run", client_name="Client", brief="Brief", goal={}, virtual_now=START,
        world={"mcp_url": "http://world.invalid/mcp", "operator_token": "test"},
    )
    assert accepted["accepted"]
    front._market = agent
    front.deliver(event_id="MW-01", kind="mail.received", virtual_now=START, payload=mail("Hello?"))
    assert agent._records("inbound", "p1_cto")


# ------------------------------------------------------------------ M-15
def test_m15_the_release_documents_describe_the_market_agent(tmp_path):
    from operator_agent.release_docs import generate_release_docs
    from operator_agent.simhours_mcp.market_agent import ROLE_TOOLS

    docs = generate_release_docs(Path(__file__).parents[2], output_dir=tmp_path)
    text = {name: path.read_text(encoding="utf-8") for name, path in docs.items()}
    for name in ("ARCHITECTURE.md", "CONTEXT.md", "AUTONOMY.md", "CLAIMS.md"):
        assert "MarketAgent" in text[name], name
    for role in ROLE_TOOLS:
        assert f"| {role} |" in text["CONTEXT.md"]
    assert "does not use the registries" in text["ARCHITECTURE.md"]
    for name in ("ARCHITECTURE.md", "CONTEXT.md", "AUTONOMY.md", "CLAIMS.md"):
        committed = (Path(__file__).parents[2] / name).read_text(encoding="utf-8")
        assert "MarketAgent" in committed, f"regenerate {name}"
