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
