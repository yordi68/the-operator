"""P2-05: research findings and stakeholder answers reach outreach, scoped per prospect."""
from __future__ import annotations

import json

from operator_agent.contracts import parse_owner_command


def test_outreach_gets_prospect_research_facts_and_stakeholder_answers_only(
    make_harness, make_event, seed_prospect, recording_model_cls
):
    model = recording_model_cls()
    harness = make_harness(model=model)
    service = harness.service
    seed_prospect(service, prospect_id="team-alpha", contact_id="contact-alpha", company="Alpha")
    seed_prospect(service, prospect_id="team-beta", contact_id="contact-beta", company="Beta")

    alpha_fact_id = service.remember_fact(
        scope="prospect",
        scope_id="team-alpha",
        key="fact:discovery_note",
        value="Alpha research finding marker from sourced discovery.",
        source="proposal:research-alpha",
    )
    beta_fact_id = service.remember_fact(
        scope="prospect",
        scope_id="team-beta",
        key="fact:discovery_note",
        value="Beta secret research finding must not leak.",
        source="proposal:research-beta",
    )
    service.remember_fact(
        scope="work",
        scope_id="other-work",
        key="fact:note",
        value="Unrelated work fact must not leak.",
        source="test",
    )
    answer = service.submit_owner_command(
        parse_owner_command(
            {
                "command_id": "p2-05-stakeholder-answer",
                "type": "stakeholder_answer",
                "issued_at": service._now().isoformat(),
                "topic": "pricing",
                "question": "What pricing rule should outreach know?",
                "answer": "Stakeholder answer marker: quote only the registered list price.",
                "scope": "business",
                "activate_as_rule": False,
            }
        ),
        harness.settings.stakeholder_token,
    )
    assert answer["status"] == "applied"

    first = service.ingest_event(
        make_event(
            "p2-05-alpha-new",
            "new_prospect",
            event_id="evt-p2-05-alpha-new",
            prospect_id="team-alpha",
            contact_id="contact-alpha",
            metadata={"product_id": "forge", "company": "Alpha"},
        ),
        harness.settings.source_token,
    )
    assert first["status"] == "accepted"
    service.run_until_idle()

    reply = service.ingest_event(
        make_event(
            "p2-05-beta-reply",
            "reply",
            event_id="evt-p2-05-beta-reply",
            prospect_id="team-beta",
            contact_id="contact-beta",
            metadata={"product_id": "forge", "company": "Beta"},
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert reply["status"] == "accepted"
    service.run_until_idle()

    engagement_tasks = [task for task in model.tasks if task.agent_id == "prospect_engagement"]
    alpha_task = next(
        task
        for task in engagement_tasks
        if task.kind == "engagement.first_contact"
        and (task.context.get("work", {}).get("prospect") or {}).get("prospect_id") == "team-alpha"
    )
    beta_task = next(
        task
        for task in engagement_tasks
        if task.kind == "engagement.reply"
        and (task.context.get("work", {}).get("prospect") or {}).get("prospect_id") == "team-beta"
    )

    alpha_facts = alpha_task.context["work"]["memory_facts"]
    alpha_values = [fact["value"] for fact in alpha_facts]
    assert any("Alpha research finding marker" in value for value in alpha_values)
    assert any("Stakeholder answer marker" in value for value in alpha_values)
    assert all("Beta secret research finding" not in value for value in alpha_values)
    assert all("Unrelated work fact" not in value for value in alpha_values)
    alpha_rendered = json.dumps(alpha_task.context, sort_keys=True) + "\n" + alpha_task.instructions
    assert "Beta secret research finding" not in alpha_rendered
    assert "Unrelated work fact" not in alpha_rendered
    alpha_context_trace = service.db.fetch_one(
        "SELECT data FROM traces WHERE kind='context_assembled' AND agent_id='prospect_engagement' "
        "AND work_item_id=? ORDER BY rowid DESC LIMIT 1",
        (alpha_task.task.get("work_item_id"),),
    )
    trace_data = json.loads(alpha_context_trace["data"])
    assert f"memory:{alpha_fact_id}" in trace_data["source_ids"]
    assert f"memory:{beta_fact_id}" not in trace_data["source_ids"]
    assert any(
        str(source_id).startswith("memory:")
        and fact_id != alpha_fact_id
        for source_id, fact_id in (
            (sid, sid.split(":", 1)[1]) for sid in trace_data["source_ids"] if str(sid).startswith("memory:")
        )
    ), "stakeholder answer memory entry should be in outreach source ids"

    beta_facts = beta_task.context["work"]["memory_facts"]
    beta_values = [fact["value"] for fact in beta_facts]
    assert any("Beta secret research finding" in value for value in beta_values)
    assert any("Stakeholder answer marker" in value for value in beta_values)
    # Stakeholder answers are business-wide; the other prospect's facts are not.
    assert all("Alpha research finding marker" not in value for value in beta_values)
    beta_rendered = json.dumps(beta_task.context, sort_keys=True) + "\n" + beta_task.instructions
    assert "Alpha research finding marker" not in beta_rendered
    assert "Unrelated work fact" not in beta_rendered


def test_outreach_rendered_sections_always_include_prospect_facts_with_ten_products(
    make_harness, make_event, seed_prospect, recording_model_cls
):
    import copy

    from operator_agent.registries.defaults import PRODUCTS_DEFAULT

    model = recording_model_cls()
    harness = make_harness(
        model=model,
        settings_overrides={"follow_up_delay_hours": 1, "weekly_report_interval_days": 30},
    )
    service = harness.service
    template = copy.deepcopy(PRODUCTS_DEFAULT[1])
    for index in range(8):
        product_id = f"extra-product-{index}"
        data = copy.deepcopy(template)
        data["product_id"] = product_id
        data["name"] = f"Extra product {index}"
        data["claims"] = [
            {**claim, "claim_id": f"{product_id}-{claim['claim_id']}"}
            for claim in data["claims"]
        ]
        service.registry.insert_entry(
            "product", data, status="active", change_reason="p2-05 rendered test"
        )
    seed_prospect(service, prospect_id="team-alpha", contact_id="contact-alpha", company="Alpha")
    seed_prospect(service, prospect_id="team-beta", contact_id="contact-beta", company="Beta")
    service.remember_fact(
        scope="prospect",
        scope_id="team-alpha",
        key="fact:discovery_note",
        value="Alpha rendered research finding marker from sourced discovery.",
        source="proposal:research-alpha",
    )
    service.remember_fact(
        scope="prospect",
        scope_id="team-beta",
        key="fact:discovery_note",
        value="Beta secret rendered finding must not leak.",
        source="proposal:research-beta",
    )
    answer = service.submit_owner_command(
        parse_owner_command(
            {
                "command_id": "p2-05-rendered-answer",
                "type": "stakeholder_answer",
                "issued_at": service._now().isoformat(),
                "topic": "pricing",
                "question": "What pricing answer must render?",
                "answer": "Rendered stakeholder answer marker: quote only the registered list price.",
                "scope": "business",
                "activate_as_rule": False,
            }
        ),
        harness.settings.stakeholder_token,
    )
    assert answer["status"] == "applied"

    queued = service.ingest_event(
        make_event(
            "p2-05-rendered-new",
            "new_prospect",
            event_id="evt-p2-05-rendered-new",
            prospect_id="team-alpha",
            contact_id="contact-alpha",
            metadata={"product_id": "forge", "company": "Alpha"},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    first_contact = next(
        task
        for task in model.tasks
        if task.agent_id == "prospect_engagement" and task.kind == "engagement.first_contact"
    )
    first_sections = {section["name"]: section["text"] for section in first_contact.sections}
    assert "memory_facts" in first_sections
    first_rendered = "\n".join(section["text"] for section in first_contact.sections)
    assert "Alpha rendered research finding marker" in first_rendered
    assert "Rendered stakeholder answer marker" in first_rendered
    assert "Beta secret rendered finding must not leak" not in first_rendered

    trace_row = harness.db.fetch_one(
        "SELECT data FROM traces WHERE kind='context_assembled' "
        "AND agent_id='prospect_engagement' AND work_item_id=? ORDER BY rowid DESC LIMIT 1",
        (first_contact.task["work_item_id"],),
    )
    trace_sections = {section["name"]: section for section in json.loads(trace_row["data"])["sections"]}
    assert trace_sections["memory_facts"]["protected"] is True

    harness.clock.advance(hours=1)
    tick = service.heartbeat_tick()
    assert tick["follow_ups"] == 1
    service.run_until_idle()
    follow_up = next(
        task
        for task in model.tasks
        if task.agent_id == "prospect_engagement" and task.kind == "engagement.follow_up"
    )
    follow_sections = {section["name"]: section["text"] for section in follow_up.sections}
    assert "memory_facts" in follow_sections
    follow_rendered = "\n".join(section["text"] for section in follow_up.sections)
    assert "Alpha rendered research finding marker" in follow_rendered
    assert "Rendered stakeholder answer marker" in follow_rendered
    assert "Beta secret rendered finding must not leak" not in follow_rendered


def test_very_large_fact_store_is_capped_deterministically_and_outreach_still_runs(
    make_harness, make_event, seed_prospect, recording_model_cls
):
    from operator_agent.context.assembler import (
        _OUTREACH_FACT_TOKEN_CAP,
        _OUTREACH_MAX_FACTS,
        _bounded_outreach_facts,
    )
    from operator_agent.core.tokens import estimate_tokens

    model = recording_model_cls()
    harness = make_harness(model=model)
    service = harness.service
    seed_prospect(service)
    for index in range(120):
        service.remember_fact(
            scope="prospect",
            scope_id="synthetic-team",
            key=f"fact:bulk-{index:03d}",
            value=f"Bulk fact {index:03d} " + ("long research detail " * 40) + f" tail-{index:03d}",
            source=f"proposal:research-bulk-{index:03d}",
        )
    queued = service.ingest_event(
        make_event(
            "p2-05-many-facts",
            "new_prospect",
            event_id="evt-p2-05-many-facts",
            metadata={},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='first_contact'"
    )
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    task = next(
        task
        for task in model.tasks
        if task.agent_id == "prospect_engagement" and task.kind == "engagement.first_contact"
    )
    section = next(s for s in task.sections if s["name"] == "memory_facts")
    rendered_facts = json.loads(section["text"])
    assert 1 <= len(rendered_facts) <= _OUTREACH_MAX_FACTS
    token_text = json.dumps(rendered_facts, sort_keys=True, separators=(",", ":"))
    assert estimate_tokens(token_text) <= _OUTREACH_FACT_TOKEN_CAP
    assert any("Bulk fact" in str(fact.get("value")) for fact in rendered_facts)

    # Same facts in a different input order produce the same bounded selection.
    fixed = [
        {
            "entry_id": f"mem-{index:03d}",
            "scope": "prospect",
            "scope_id": "team-fixed",
            "key": f"fact:{index:03d}",
            "value": f"Fixed fact {index:03d}",
            "source": f"proposal:research-{index:03d}",
            "source_type": "record",
            "observed_at": f"2026-12-23T12:{index % 60:02d}:00+00:00",
            "meta": {},
        }
        for index in range(80)
    ]
    forward = _bounded_outreach_facts(fixed)
    backward = _bounded_outreach_facts(list(reversed(fixed)))
    dump = lambda rows: json.dumps(rows, sort_keys=True, separators=(",", ":"))  # noqa: E731
    assert forward
    assert len(forward) <= _OUTREACH_MAX_FACTS
    assert estimate_tokens(dump(forward)) <= _OUTREACH_FACT_TOKEN_CAP
    assert dump(forward) == dump(backward)
