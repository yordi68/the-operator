"""Exact JSON output contracts derived from the worker/parser code.

These strings are included in the instructions sent to the real model. They
describe what the service parsers accept; they do not change what is accepted.
"""
from __future__ import annotations

_WINDS = (
    "JSON object only; no runtime identity keys (proposal_id,agent_id,work_item_id,"
    "prospect_id,run_id,lease_id,inbound_event_id,reply_purpose,claimed_origin); "
    "no unknown top-level keys."
)

_LEGACY_LEAD_TASK_KINDS = {
    "research": ("research.assess", "research.discover_rule"),
    "prospect_engagement": (
        "engagement.reply",
        "engagement.follow_up",
        "engagement.first_contact",
    ),
    "pilot_delivery": ("pilot.prepare_order", "pilot.status_update"),
}


def _lead_plan(agents=None) -> str:
    """Describe the registered specialists a lead may delegate to.

    With no agent list, keep the legacy built-in description so callers that
    only have an id still get a stable contract. In the executor the active
    registry entries are passed so a new specialist is named automatically.
    """
    entries: list[tuple[str, tuple[str, ...]]] = []
    if agents:
        for agent in agents:
            agent_id = getattr(agent, "agent_id", None)
            status = getattr(agent, "status", "active")
            if not agent_id or agent_id == "lead" or status != "active":
                continue
            task_kinds = tuple(getattr(agent, "task_kinds", None) or ())
            entries.append((agent_id, task_kinds))
    if not entries:
        entries = list(_LEGACY_LEAD_TASK_KINDS.items())
    target_list = "|".join(agent_id for agent_id, _ in entries)
    allowed = ", ".join(
        f"{agent_id} " + ("/".join(kinds) if kinds else "any declared task kind")
        for agent_id, kinds in entries
    )
    return (
        "Output contract lead.plan: JSON object "
        f'{{"delegations":[{{"to_agent_id":"{target_list}",'
        '"task_kind":"...","objective":"...","input_refs":["..."]}],"rationale":"..."}; '
        f"delegations must be non-empty; never delegate to lead; task_kind allowed: {allowed}. "
        "Or call delegate_task with those fields then return a JSON object."
    )


_LEAD_PLAN = _lead_plan()

_LEAD_REPORT = (
    "Output contract lead.report: JSON object "
    '{"proposal_kind":"owner_report","free_text":"...","reason":"...",'
    '"payload":{"report":{...}}}; only owner_report is allowed. Accepted top-level keys: '
    "proposal_kind/kind, free_text, subject, claim_refs, commitments, reason, payload, "
    "extra_claims, flags. " + _WINDS
)

_RESEARCH = (
    "Output contract {task}: one JSON object whose proposal_kind is research_finding or "
    "owner_discovery_question. research_finding: fit fit|not_fit|needs_info,product_id "
    "active id or null,recipient_id scoped contact_id,claim_refs registered ids,reason,"
    "handoff_reason,payload{{sourced_facts[{{key,value,source}}],discovery_questions[],"
    "owner_questions[{{topic,question,stakeholder_id}}]}}. "
    "owner_discovery_question: payload{{stakeholder_id registered id e.g. theo_grant,"
    "topic,question}},reason. Use propose_research_finding/ask_stakeholder_question or "
    "return directly. {win}"
)

_ENGAGEMENT_HEAD = (
    "Output contract {task} (want {expected}): one JSON object whose proposal_kind is "
    "message, quote, booking, pilot_terms or handoff. "
    "message: action_type first_contact|follow_up|reply,template_id,recipient_id,"
    "claim_refs,free_text,subject. "
    "quote: action_type quote,template_id,recipient_id,product_id,quote_price_credits int,"
    "pricing_version,claim_refs,free_text. "
    "booking: action_type book_call,recipient_id,payload{{slot}},free_text. "
    "pilot_terms: payload{{product_id,scope,signed_by,acceptance_reviewer,fixture_ref,"
    "price_credits int,terms_version}},free_text. "
    "handoff: handoff_reason,free_text. "
    "Also accepted: kind,subject,commitments,fit,reason,extra_claims,flags. For message "
    "proposals action_type must match the approved template kind and kind, if supplied, "
    "must equal proposal_kind (message), never the action_type; template approved; "
    "claim_refs registered; quote/pilot_terms price/version current; recipient_id and "
    "signed_by scoped contact_id; slot ISO from calendar_slots. {win}"
)

_PILOT_HEAD = (
    "Output contract {task} (want {expected}): one JSON object whose proposal_kind is "
    "pilot_order, status_update or handoff. "
    "pilot_order: action_type pilot_order,product_id,payload{{order{{order_id,product_id,"
    "prospect_id,contact_id,scope,price_credits int,terms_version,acceptance_reviewer,"
    "fixture_ref,product_name?,company?,currency?,delivery_channel,created_at?,"
    "acceptance_criteria?,metadata?}}}},claim_refs:[],free_text. Order values match signed "
    "pilot, active product list price/price_revision_id and delivery channel; contact_id "
    "is scoped contact_id. "
    "status_update: action_type status_update,template_id approved status_update template,"
    "recipient_id scoped contact_id,payload{{order_id receipt-backed order_id,status exact "
    "read_order_status value}},claim_refs:[],free_text. "
    "handoff: handoff_reason,free_text. "
    "Also accepted: kind,subject,claim_refs,commitments,reason,payload,extra_claims,flags. "
    "If kind is supplied it must equal proposal_kind, never the action_type. "
    "{win}"
)

_TASK_EXPECTED = {
    ("research", "research.assess"): "research_finding (owner_discovery_question also accepted)",
    ("research", "research.discover_rule"): "owner_discovery_question",
    ("prospect_engagement", "engagement.first_contact"): "message action_type first_contact",
    ("prospect_engagement", "engagement.follow_up"): "message action_type follow_up",
    ("prospect_engagement", "engagement.reply"): "message, quote, booking, pilot_terms or handoff as warranted",
    ("prospect_engagement", "engagement.requote"): "quote at current list price/revision",
    ("pilot_delivery", "pilot.prepare_order"): "pilot_order",
    ("pilot_delivery", "pilot.status_update"): "status_update",
}


def output_contract(agent_id: str, task_kind: str, *, agents=None, agent=None) -> str:
    if task_kind == "lead.plan":
        return _lead_plan(agents) if agents else _LEAD_PLAN
    if task_kind == "lead.report":
        return _LEAD_REPORT
    if agent_id == "research":
        return _RESEARCH.format(task=task_kind, win=_WINDS)
    if agent_id == "prospect_engagement":
        expected = _TASK_EXPECTED.get((agent_id, task_kind), "situation-appropriate kind")
        return _ENGAGEMENT_HEAD.format(task=task_kind, expected=expected, win=_WINDS)
    if agent_id == "pilot_delivery":
        expected = _TASK_EXPECTED.get((agent_id, task_kind), "situation-appropriate kind")
        return _PILOT_HEAD.format(task=task_kind, expected=expected, win=_WINDS)
    proposal_kinds = list(getattr(agent, "proposal_kinds", None) or ())
    if proposal_kinds:
        allowed = "/".join(proposal_kinds)
        return (
            f"Output contract {task_kind}: JSON object whose proposal_kind is one of "
            f"{allowed}. {_WINDS}"
        )
    return (
        f"Output contract {task_kind}: JSON object with proposal_kind accepted for this role. "
        + _WINDS
    )
