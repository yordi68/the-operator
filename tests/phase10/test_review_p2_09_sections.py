"""P2-09: the scripted model reads only rendered prompt sections, and context gaps are fixed."""
from __future__ import annotations

import copy
import json
from datetime import UTC, datetime

from operator_agent.context.assembler import ContextAssembler
from operator_agent.contracts.model import ModelTask
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import Database
from operator_agent.registries.defaults import (
    INSTRUCTIONS_DEFAULT,
    OWNER_DEFAULT,
    PRODUCTS_DEFAULT,
)
from operator_agent.registries.store import RegistryStore

START = datetime(2026, 12, 23, 12, tzinfo=UTC)


def _registry(tmp_path):
    clock = DeterministicClock(START)
    db = Database(tmp_path / "registry.sqlite")
    db.migrate()
    registry = RegistryStore(db, clock)
    registry.seed_defaults()
    return db, registry, clock


def test_scripted_model_reads_rendered_sections_not_structured_context():
    real_offer = {
        "product_id": "forge",
        "name": "Forge",
        "delivers": "One accepted backlog item",
        "for_whom": "Small software teams",
        "claims": [
            {
                "claim_id": "forge-c1",
                "wording": "Real rendered claim wording",
                "verified": True,
                "evidence_file": "evidence/forge.md",
            }
        ],
        "limits": ["No full production migration"],
    }
    task = ModelTask(
        kind="engagement.reply",
        agent_id="prospect_engagement",
        model="scripted-operator-v1",
        instructions="Respond as the Operator.",
        max_output_tokens=900,
        sections=[
            {
                "name": "prospect",
                "text": json.dumps(
                    {
                        "prospect_id": "real-prospect",
                        "company": "Real Co",
                        "primary_contact_id": "real-contact",
                    }
                ),
            },
            {
                "name": "contact",
                "text": json.dumps(
                    {"contact_id": "real-contact", "prospect_id": "real-prospect"}
                ),
            },
            {
                "name": "latest_event",
                "text": json.dumps(
                    {
                        "event_id": "evt-1",
                        "text": "How much does the pilot cost?",
                        "metadata": {"product_id": "forge"},
                    }
                ),
            },
            {"name": "product_offer_and_claims", "text": json.dumps([real_offer])},
            {
                "name": "current_terms",
                "text": json.dumps(
                    {
                        "prices": [
                            {
                                "product_id": "forge",
                                "name": "Forge",
                                "list_price_credits": 600,
                                "price_revision_id": "V1",
                                "currency": "credits",
                                "discount_policy": "owner approval",
                            }
                        ]
                    }
                ),
            },
            {
                "name": "approved_templates",
                "text": json.dumps(
                    {
                        "quote_v1": {
                            "free_text_sentences": [
                                "Sentence 0",
                                "Sentence 1",
                                "Sentence 2",
                                "Sentence 3",
                                "Sentence 4",
                                "Rendered quote courtesy.",
                            ]
                        }
                    }
                ),
            },
        ],
        # Deliberately contradictory structured mirror: a real model never sees it.
        context={
            "business": {
                "products": [
                    {
                        "product_id": "decoy-product",
                        "name": "Decoy",
                        "list_price_credits": 99999,
                        "price_revision_id": "V9",
                        "claims": [
                            {
                                "claim_id": "decoy-claim",
                                "wording": "DECOY CLAIM MUST NOT BE USED",
                                "verified": True,
                            }
                        ],
                    }
                ],
                "templates": {},
            },
            "work": {
                "prospect": {"prospect_id": "decoy-prospect", "company": "Decoy Co"},
                "contact": {"contact_id": "decoy-contact"},
                "latest_event": {
                    "event_id": "evt-decoy",
                    "text": "How much does the pilot cost?",
                    "metadata": {"product_id": "decoy-product"},
                },
            },
        },
        task={"purpose": "reply", "prospect_id": "real-prospect", "now": START.isoformat()},
    )

    response = ScriptedModel().invoke(task)
    output = response.output

    assert output["proposal_kind"] == "quote"
    assert output["recipient_id"] == "real-contact"
    assert output["product_id"] == "forge"
    assert output["quote_price_credits"] == 600
    assert output["pricing_version"] == "V1"
    assert "Real rendered claim wording" in output["free_text"]
    assert "DECOY CLAIM" not in output["free_text"]
    assert "decoy" not in json.dumps(output, sort_keys=True).lower()


def test_requote_and_owner_discovery_work_data_reach_rendered_sections(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    work = {
        "now": START.isoformat(),
        "prospect": {
            "prospect_id": "team-1",
            "company": "Team One",
            "primary_contact_id": "contact-1",
        },
        "contact": {"contact_id": "contact-1", "prospect_id": "team-1"},
        "work_item": {"work_item_id": "work-1", "purpose": "reprice"},
        "work_brief": {"purpose": "reprice", "prospect_id": "team-1"},
        "requote": {
            "original_action_id": "act-original-requote",
            "product_id": "forge",
            "contact_id": "contact-1",
        },
        "owner_discovery": {
            "topic": "pricing",
            "stakeholder_id": "theo_grant",
            "question": "What pricing rule should apply?",
        },
    }
    raw = {"business": {}, "work": copy.deepcopy(work), "all_prospect_ids": ["team-1"]}

    engagement = assembler.assemble(
        agent=registry.agent("prospect_engagement"),
        task_kind="engagement.requote",
        variant="reply",
        task={"purpose": "reprice"},
        raw=copy.deepcopy(raw),
    )
    engagement_sections = {section["name"]: section for section in engagement.sections}
    assert "requote" in engagement_sections
    assert engagement_sections["requote"]["protected"] is True
    assert "act-original-requote" in engagement.rendered_text
    assert engagement.trace.registry_versions is not None
    assert engagement.data["work"]["requote"]["original_action_id"] == "act-original-requote"

    research = assembler.assemble(
        agent=registry.agent("research"),
        task_kind="research.discover_rule",
        variant=None,
        task={"purpose": "owner_discovery"},
        raw=copy.deepcopy(raw),
    )
    research_sections = {section["name"]: section for section in research.sections}
    assert "owner_discovery" in research_sections
    assert "What pricing rule should apply?" in research.rendered_text
    assert "theo_grant" in research.rendered_text

    lead = assembler.assemble(
        agent=registry.agent("lead"),
        task_kind="lead.plan",
        variant=None,
        task={"purpose": "owner_discovery"},
        raw=copy.deepcopy(raw),
    )
    lead_sections = {section["name"]: section for section in lead.sections}
    assert "owner_discovery" in lead_sections
    assert "pricing" in lead.rendered_text


def test_owner_discovery_model_call_sees_real_topic_and_question(
    make_harness, seed_prospect, recording_model_cls
):
    harness = make_harness(model=recording_model_cls())
    service = harness.service
    seed_prospect(service)
    queued = service.queue_owner_discovery(
        topic="pricing",
        stakeholder_id="theo_grant",
        question="What pricing rule should apply?",
        prospect_id="synthetic-team",
    )
    assert queued["created"] is True
    service.run_until_idle()

    research_tasks = [
        task for task in harness.model.tasks if task.kind == "research.discover_rule"
    ]
    assert research_tasks, "research.discover_rule was not called"
    sections = {section["name"]: section for section in research_tasks[-1].sections}
    assert "owner_discovery" in sections
    assert "What pricing rule should apply?" in sections["owner_discovery"]["text"]
    assert "pricing" in sections["owner_discovery"]["text"]

    action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='stakeholder_question'"
    )
    assert action is not None
    payload = json.loads(action["payload"])
    assert payload["topic"] == "pricing"
    assert payload["question"] == "What pricing rule should apply?"


def _business_raw() -> dict:
    product = copy.deepcopy(PRODUCTS_DEFAULT[0])
    product.update(
        {
            "registry_version": "product-v1",
            "price_revision_id": "V1",
            "list_price_credits": 600,
            "currency": "simulated_credits",
            "discount_policy": "List price only unless the owner approves in writing.",
            "pilot_terms": {"scope": "one scoped client request/order"},
            "delivery_channel": {"adapter": "forge_factory_v1", "config": {}},
            "objections": [],
        }
    )
    templates = {
        item["template_id"]: {
            "template_id": item["template_id"],
            "version": item["version"],
            "kind": item["kind"],
            "status": item["status"],
            "subject_template": item["subject_template"],
            "body_template": item["body_template"],
            "allowed_free_text": item["allowed_free_text"],
            "requires_approval": item["requires_approval"],
            "free_text_sentences": item["free_text_sentences"],
        }
        for item in INSTRUCTIONS_DEFAULT
    }
    return {
        "owner": copy.deepcopy(OWNER_DEFAULT),
        "products": [product],
        "templates": templates,
    }


def test_owner_rules_render_for_research_and_report_data_is_protected_for_lead(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    base_work = {
        "now": START.isoformat(),
        "prospect": {
            "prospect_id": "team-1",
            "company": "Team One",
            "primary_contact_id": "contact-1",
            "need_type": "forge",
            "budget_credits": 1200,
        },
        "contacts": [{"contact_id": "contact-1", "prospect_id": "team-1"}],
    }
    research = assembler.assemble(
        agent=registry.agent("research"),
        task_kind="research.assess",
        variant=None,
        task={"purpose": "new_prospect"},
        raw={
            "business": _business_raw(),
            "work": copy.deepcopy(base_work),
            "all_prospect_ids": ["team-1"],
        },
        enforce_required=True,
    )
    research_sections = {section["name"]: section for section in research.sections}
    assert "current_owner_rules" in research_sections
    assert "R03" in research_sections["current_owner_rules"]["text"]
    assert research_sections["current_owner_rules"]["protected"] is True

    raw = {
        "business": _business_raw(),
        "work": {
            "now": START.isoformat(),
            "work_item": {
                "work_item_id": "work-report",
                "purpose": "weekly_report",
            },
            "work_brief": {"purpose": "weekly_report"},
            "pipeline_aggregates": {
                "filler": ["aggregate row " * 20 for _ in range(80)]
            },
            "report_data": {
                "goal": "qualified_calls_booked",
                "goal_target": 6,
                "qualified_calls": 4,
                "forecast_summary": {"evaluated_count": 2},
            },
        },
        "all_prospect_ids": [],
    }
    lead = assembler.assemble(
        agent=registry.agent("lead"),
        task_kind="lead.report",
        variant=None,
        task={"purpose": "weekly_report"},
        raw=raw,
        enforce_required=True,
    )
    lead_sections = {section["name"]: section for section in lead.sections}
    assert "report_data" in lead_sections
    assert lead_sections["report_data"]["protected"] is True
    assert '"evaluated_count":2' in lead_sections["report_data"]["text"].replace(" ", "")
    assert not any(
        item.startswith("report_data:")
        for item in lead.trace.truncated_fields
    )


def test_engagement_templates_are_task_scoped_and_contact_and_prospect_are_protected(
    tmp_path,
):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    raw = {
        "business": _business_raw(),
        "work": {
            "now": START.isoformat(),
            "prospect": {
                "prospect_id": "team-1",
                "company": "Team One",
                "primary_contact_id": "contact-1",
                "need_type": "forge",
                "budget_credits": 1200,
            },
            "contact": {
                "contact_id": "contact-1",
                "prospect_id": "team-1",
                "name": "Casey",
                "email": "casey@example.test",
                "consent": "unknown",
            },
            "opportunity": {
                "opportunity_id": "opp-1",
                "prospect_id": "team-1",
                "product_id": "forge",
            },
            "fit_finding": {
                "fit": "fit",
                "product_id": "forge",
                "recipient_id": "contact-1",
                "reason": "fits",
                "payload": {"discovery_questions": ["What must a passing change preserve?"]},
            },
            "commitments": [],
            "calendar_slots": [START.isoformat()],
        },
        "all_prospect_ids": ["team-1"],
    }
    follow_up = assembler.assemble(
        agent=registry.agent("prospect_engagement"),
        task_kind="engagement.follow_up",
        variant="follow_up",
        task={"purpose": "follow_up"},
        raw=copy.deepcopy(raw),
        enforce_required=True,
    )
    follow_sections = {section["name"]: section for section in follow_up.sections}
    assert "prospect" in follow_sections and follow_sections["prospect"]["protected"] is True
    assert "contact" in follow_sections and follow_sections["contact"]["protected"] is True
    assert follow_up.data["business"]["templates"].keys() == {"follow_up_v1"}
    assert not any(
        item.startswith(("prospect:", "contact:"))
        for item in follow_up.trace.truncated_fields
    )

    first_contact = assembler.assemble(
        agent=registry.agent("prospect_engagement"),
        task_kind="engagement.first_contact",
        variant="first_contact",
        task={"purpose": "first_contact"},
        raw=copy.deepcopy(raw),
        enforce_required=True,
    )
    assert first_contact.data["business"]["templates"].keys() == {"first_contact_v1"}

    reply = assembler.assemble(
        agent=registry.agent("prospect_engagement"),
        task_kind="engagement.reply",
        variant="reply",
        task={"purpose": "reply"},
        raw=copy.deepcopy(raw),
        enforce_required=True,
    )
    assert set(reply.data["business"]["templates"]) >= {
        "reply_v1",
        "quote_v1",
        "scope_clarification_v1",
    }
