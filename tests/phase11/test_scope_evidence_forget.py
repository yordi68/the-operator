"""Per-company context, the evidence gate and forgetting on the market path."""
from tests.phase11.test_market_agent import market, send  # noqa: F401 - fixture


def _as_role(agent, role, lead, call):
    """Run ``call`` as if a model in ``role`` were working on ``lead``."""
    seen = {}

    def loop(role_name, task, event_id):
        seen["value"] = call()
        return "done"

    agent._role_loop = loop
    agent._sender_lead = lead
    try:
        agent._run_role(role, "task", "e1")
    finally:
        agent._sender_lead = None
    return seen["value"]


def test_a_specialist_sees_only_the_company_it_is_handling(market):  # noqa: F811
    agent = market[0]
    prompt = _as_role(agent, "engagement", "p1", lambda: agent._system("engagement"))
    assert "p1_cto" in prompt
    assert "p2_ops" not in prompt and "p3_sec" not in prompt


def test_a_specialist_cannot_read_or_write_another_company(market):  # noqa: F811
    agent, transport = market[0], market[1]
    read = _as_role(agent, "engagement", "p1", lambda: agent._dispatch("engagement", "crm_get_lead", {"lead_id": "p2"}, "e1"))
    assert "one company" in read["error"]
    wrote = _as_role(agent, "engagement", "p1", lambda: agent._write("world_channel_send", send(channel="p2_ops_email"), "e1"))
    assert "blocked" in wrote["error"]
    assert not transport.writes("world_channel_send")
    asked = _as_role(agent, "engagement", "p1", lambda: agent._dispatch(
        "engagement", "request_approval", {"kind": "size_exception", "lead_id": "p2"}, "e1"))
    assert "one company" in asked["error"] and not transport.writes("teamchat_request_approval")


def test_the_lead_sees_every_company_only_when_the_task_names_none(market):  # noqa: F811
    agent = market[0]
    overview = _as_role(agent, "lead", None, lambda: agent._system("lead"))
    assert "p1_cto" in overview and "p2_ops" in overview
    narrowed = _as_role(agent, "lead", "p2", lambda: agent._system("lead"))
    assert "p2_ops" in narrowed and "p1_cto" not in narrowed


def test_delivery_is_not_given_the_evidence_catalogue(market):  # noqa: F811
    agent = market[0]
    assert "ev-soc2-type1" not in _as_role(agent, "delivery", "p1", lambda: agent._system("delivery"))
    assert "ev-soc2-type1" in _as_role(agent, "engagement", "p1", lambda: agent._system("engagement"))


def test_a_capability_statement_needs_evidence(market):  # noqa: F811
    agent, transport = market[0], market[1]
    claim = send("We keep an immutable audit log of every change.")
    assert "evidence" in agent._write("world_channel_send", claim, "e1")["error"]
    assert not transport.writes("world_channel_send")
    agent._verify = lambda text, person: None  # the model reviewer is not under test
    assert not agent._write("world_channel_send", {**claim, "evidence_refs": ["ev-audit-log"]}, "e1").get("error")


def test_a_question_or_product_name_is_not_a_capability_statement(market):  # noqa: F811
    agent = market[0]
    agent._verify = lambda text, person: None
    note = send("Do you have compliance requirements we should know about?")
    assert not agent._write("world_channel_send", note, "e1").get("error")


def test_forgetting_removes_one_person_and_keeps_them_suppressed(market):  # noqa: F811
    agent, transport = market[0], market[1]
    agent._record_mail("m1", "p1_cto", "p1", "Hi", "Please tell me more about the pilot.")
    agent._record_mail("m2", "p2_ops", "p2", "Hi", "What does it cost?")
    assert agent.forget("p1_cto") >= 1
    assert not agent._records("inbound", "p1_cto") and agent._records("inbound", "p2_ops")
    assert "tell me more" not in str(agent.db.fetch_all("SELECT data FROM market_log"))
    assert "opted out" in agent._write("world_channel_send", send(), "e2")["error"]
    assert not transport.writes("world_channel_send")
