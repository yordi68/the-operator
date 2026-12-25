"""Phase 2 context assembly, compaction and registry validation tests.

Ported from the prototype ``contexts.ContextAssembler`` and
``registry.default_registry`` tests onto the canonical ``context.assembler``,
database-backed ``RegistryStore`` and ``registries.store.load_registry_files``.
Byte caps map to per-agent token budgets from the seeded contextual recipes
(3,000 first-contact / 6,000 reply for Prospect Engagement).
"""
import copy
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from operator_agent.context.assembler import ContextAssembler
from operator_agent.core.clock import DeterministicClock
from operator_agent.persistence.db import Database
from operator_agent.registries.defaults import AGENTS_DEFAULT
from operator_agent.registries.store import (
    RegistryStore,
    RegistryValidationError,
    load_registry_files,
)

START = datetime(2026, 12, 23, 12, tzinfo=UTC)


def _registry(tmp_path):
    clock = DeterministicClock(START)
    db = Database(tmp_path / "registry.sqlite")
    db.migrate()
    registry = RegistryStore(db, clock)
    registry.seed_defaults()
    return db, registry, clock


def test_context_isolates_scope_and_discards_non_recipe_fields(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    raw = {
        "business": {},
        "work": {
            "prospect": {"prospect_id": "team-1", "company": "Alpha", "primary_contact_id": "contact-1"},
            "contact": {"contact_id": "contact-1", "name": "Casey", "prospect_id": "team-1"},
            "contacts": [
                {"contact_id": "contact-1", "name": "Casey", "prospect_id": "team-1"},
                {"contact_id": "contact-2", "name": "Other", "prospect_id": "team-1"},
            ],
            "messages": [
                {
                    "message_id": "msg-own",
                    "direction": "inbound",
                    "body": "own contact message",
                    "sent_at": "2026-12-23T11:00:00+00:00",
                    "event_id": "evt-own",
                    "action_type": "inbound",
                }
            ],
            "latest_event": {"event_id": "evt-own", "text": "Synthetic prospect reply", "metadata": {}},
            "commitments": [
                {
                    "commitment_id": "com-own",
                    "prospect_id": "team-1",
                    "text": "same-prospect promise",
                    "status": "open",
                    "created_at": "2026-12-23T11:00:00+00:00",
                }
            ],
            "memory_facts": [
                {
                    "entry_id": "mem-1",
                    "key": "fact:note",
                    "value": "alpha own fact",
                    "scope": "prospect",
                    "scope_id": "team-1",
                }
            ],
            "sealed_fixture": "fixture secret marker",
            "other_prospect_record": {"note": "different prospect marker"},
        },
        "all_prospect_ids": ["team-1", "team-2"],
    }

    engagement = assembler.assemble(
        agent=registry.agent("prospect_engagement"),
        task_kind="engagement.reply",
        variant="reply",
        task={"purpose": "reply"},
        raw=copy.deepcopy(raw),
    )
    rendered = json.dumps(engagement.data, sort_keys=True)

    assert "same-prospect promise" in rendered
    assert "own contact message" in rendered
    assert "fixture secret marker" not in rendered
    assert "different prospect marker" not in rendered
    assert "sealed_fixture" not in rendered
    assert "prospect:team-1" in engagement.trace.source_ids
    assert "prospect:team-2" not in engagement.trace.source_ids
    assert "prospect:team-2" in engagement.trace.excluded_scopes

    research = assembler.assemble(
        agent=registry.agent("research"),
        task_kind="research.assess",
        variant=None,
        task={"purpose": "new_prospect"},
        raw=raw,
    )
    research_rendered = json.dumps(research.data, sort_keys=True)
    assert "alpha own fact" in research_rendered
    assert "fixture secret marker" not in research_rendered
    assert "different prospect marker" not in research_rendered
    assert "memory:mem-1" in research.trace.source_ids
    assert "prospect:team-2" in research.trace.excluded_scopes


def test_assembler_enforces_token_budget_and_compacts_without_dropping_commitments(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    role = registry.agent("prospect_engagement")
    messages = [
        {
            "message_id": f"msg-{index:03d}",
            "direction": "inbound" if index % 2 == 0 else "outbound",
            "body": f"history item {index} " + ("synthetic context " * 20),
            "sent_at": (START - timedelta(minutes=60 - index)).isoformat(),
            "event_id": f"evt-{index:03d}",
            "action_type": "inbound" if index % 2 == 0 else "reply",
        }
        for index in range(40)
    ]
    raw = {
        "business": {},
        "work": {
            "prospect": {"prospect_id": "team-1", "company": "Alpha", "primary_contact_id": "contact-1"},
            "contact": {"contact_id": "contact-1", "name": "Casey", "prospect_id": "team-1"},
            "messages": messages,
            "commitments": [
                {
                    "commitment_id": "com-preserve",
                    "prospect_id": "team-1",
                    "text": "preserve commitment marker",
                    "status": "open",
                    "created_at": "2026-12-23T11:00:00+00:00",
                }
            ],
            "latest_event": {"event_id": "evt-039", "text": "Can you tell me more?", "metadata": {}},
        },
        "all_prospect_ids": ["team-1"],
    }

    reply = assembler.assemble(
        agent=role,
        task_kind="engagement.reply",
        variant="reply",
        task={"purpose": "reply"},
        raw=copy.deepcopy(raw),
    )

    assert reply.budget_tokens == role.context_recipe.budget_for("reply") == 6000
    assert reply.measured_tokens <= reply.budget_tokens
    assert reply.measured_tokens == sum(section["tokens"] for section in reply.sections)
    assert reply.trace.compacted is True
    assert reply.trace.compaction_summary
    assert reply.trace.dropped_message_ids
    assert "preserve commitment marker" in reply.rendered_text
    assert "preserve commitment marker" in json.dumps(reply.data["work"]["commitments"])
    kept = reply.data["work"]["messages"]
    assert len(kept) <= role.context_recipe.max_recent_messages
    assert len(kept) < len(messages)
    assert reply.sections[0]["name"] == "instructions_and_tools"
    assert reply.sections[0]["protected"] is True

    first_contact = assembler.assemble(
        agent=role,
        task_kind="engagement.first_contact",
        variant="first_contact",
        task={"purpose": "new_prospect"},
        raw=copy.deepcopy(raw),
    )

    assert first_contact.budget_tokens == role.context_recipe.budget_for("first_contact") == 4500
    assert first_contact.measured_tokens <= first_contact.budget_tokens
    assert first_contact.trace.compacted is True
    assert "preserve commitment marker" in first_contact.rendered_text


def test_registry_rejects_duplicate_agent_entries_and_duplicate_rule_or_tool_ids(tmp_path):
    directory = tmp_path / "registry"
    directory.mkdir()
    duplicate_agent = AGENTS_DEFAULT[0]
    (directory / "agents.json").write_text(
        json.dumps({"entries": [duplicate_agent, duplicate_agent]}), encoding="utf-8"
    )

    with pytest.raises(RegistryValidationError):
        load_registry_files(directory)

    duplicate_tool_agent = copy.deepcopy(AGENTS_DEFAULT[0])
    duplicate_tool_agent["tools"] = [
        duplicate_tool_agent["tools"][0],
        duplicate_tool_agent["tools"][0],
    ]
    from operator_agent.contracts import AgentEntry

    with pytest.raises(ValidationError):
        AgentEntry.model_validate(duplicate_tool_agent)


def test_service_context_does_not_leak_other_prospects_or_other_contact_threads(
    make_harness, make_event, seed_prospect, recording_model_cls
):
    harness = make_harness(model=recording_model_cls())
    service = harness.service
    seed_prospect(
        service,
        prospect_id="team-a",
        contact_id="contact-a",
        contacts=[
            {
                "contact_id": "contact-a",
                "name": "Alpha Contact",
                "role": "Lead",
                "email": "contact-a@market.example",
                "consent": "unknown",
            },
            {
                "contact_id": "contact-a2",
                "name": "Alpha Second",
                "role": "Engineer",
                "email": "contact-a2@market.example",
                "consent": "unknown",
            },
        ],
    )
    seed_prospect(service, prospect_id="team-b", contact_id="contact-b")
    service.remember_fact(scope="prospect", scope_id="team-a", key="fact:note", value="alpha own fact", source="test")
    service.remember_fact(scope="prospect", scope_id="team-b", key="fact:note", value="beta secret fact", source="test")
    service.remember_fact(scope="contact", scope_id="contact-a", key="fact:note", value="alpha contact fact", source="test")
    service.remember_fact(scope="contact", scope_id="contact-a2", key="fact:note", value="other contact fact", source="test")
    service.remember_fact(scope="contact", scope_id="contact-b", key="fact:note", value="beta contact fact", source="test")
    now_iso = "2026-12-23T12:00:00+00:00"
    with harness.db.transaction() as conn:
        for cid, pid, text in (
            ("com-a", "team-a", "same-prospect promise"),
            ("com-b", "team-b", "beta promise"),
        ):
            conn.execute(
                "INSERT INTO commitments(commitment_id, prospect_id, work_item_id, text, source_receipt_id, "
                "source_message, status, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (cid, pid, None, text, None, None, "open", now_iso),
            )
        for mid, pid, cid, eid, body in (
            ("msg-a", "team-a", "contact-a", "evt-a1", "alpha thread message"),
            ("msg-a2", "team-a", "contact-a2", "evt-a2", "other contact thread message"),
            ("msg-b", "team-b", "contact-b", "evt-b1", "beta secret message"),
        ):
            conn.execute(
                "INSERT INTO messages(message_id, direction, contact_id, prospect_id, thread_id, receipt_id, "
                "event_id, subject, body, action_type, metadata, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, "inbound", cid, pid, None, None, eid, "Re: scope", body, "inbound", "{}", now_iso),
            )

    queued = service.ingest_event(
        make_event("new-a", "new_prospect", event_id="evt-new-a", prospect_id="team-a", contact_id="contact-a"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]
    service.remember_fact(scope="work", scope_id=work_id, key="fact:note", value="alpha work fact", source="test")
    service.run_until_idle()

    tasks = {task.kind: task for task in harness.model.tasks}
    assert {"lead.plan", "research.assess", "engagement.first_contact"} <= set(tasks)
    research = tasks["research.assess"]
    research_text = "\n".join(section["text"] for section in research.sections)
    research_rendered = json.dumps(research.context, sort_keys=True) + "\n" + research_text
    assert research.context["work"]["prospect"]["prospect_id"] == "team-a"
    assert "alpha own fact" in research_rendered
    assert "alpha contact fact" in research_rendered
    assert "alpha work fact" in research_rendered
    assert "other contact fact" not in research_rendered
    assert "beta secret fact" not in research_rendered
    assert "beta contact fact" not in research_rendered
    assert "beta secret message" not in research_rendered
    assert "beta promise" not in research_rendered

    engagement = tasks["engagement.first_contact"]
    engagement_text = "\n".join(section["text"] for section in engagement.sections)
    engagement_rendered = json.dumps(engagement.context, sort_keys=True) + "\n" + engagement_text
    assert engagement.context["work"]["contact"]["contact_id"] == "contact-a"
    assert "same-prospect promise" in engagement_rendered
    assert "beta promise" not in engagement_rendered
    assert "beta secret fact" not in engagement_rendered

    reply_queued = service.ingest_event(
        make_event(
            "reply-a",
            "reply",
            event_id="evt-reply-a",
            text="Can you tell me more about the scope?",
            prospect_id="team-a",
            contact_id="contact-a",
        ),
        harness.settings.source_token,
    )
    assert reply_queued["status"] == "accepted"
    service.run_until_idle()
    reply_task = {task.kind: task for task in harness.model.tasks}["engagement.reply"]
    reply_text = "\n".join(section["text"] for section in reply_task.sections)
    reply_rendered = json.dumps(reply_task.context, sort_keys=True) + "\n" + reply_text
    assert reply_task.context["work"]["contact"]["contact_id"] == "contact-a"
    assert "same-prospect promise" in reply_rendered
    assert "alpha thread message" in reply_rendered
    assert "other contact thread message" not in reply_rendered
    assert "beta secret message" not in reply_rendered
    assert "beta promise" not in reply_rendered
    assert "beta secret fact" not in reply_rendered

    traces = harness.db.fetch_all(
        "SELECT data FROM traces WHERE kind='context_assembled' AND agent_id='prospect_engagement'"
    )
    assert traces
    by_task = {json.loads(row["data"])["task_kind"]: json.loads(row["data"]) for row in traces}
    assert by_task["engagement.first_contact"]["budget_tokens"] == 4500
    assert by_task["engagement.reply"]["budget_tokens"] == 6000
    for data in by_task.values():
        assert "prospect:team-b" in data["excluded_scopes"]
        assert data["measured_tokens"] <= data["budget_tokens"]


def test_each_agent_gets_only_its_own_registered_playbooks_within_budget(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    playbooks = {
        "price-question": "Never quote a price, discount or payment term the owner has not approved",
        "opt-out-handling": "Stop all outbound contact after an explicit opt-out",
        "pilot-handoff": "A pilot order requires signed scope, current terms version",
    }
    task_kinds = {
        "lead": "lead.plan",
        "research": "research.assess",
        "prospect_engagement": "engagement.reply",
        "pilot_delivery": "pilot.prepare_order",
    }
    expected_skills = {
        "lead": set(),
        "research": set(),
        "prospect_engagement": {"price-question", "opt-out-handling"},
        "pilot_delivery": {"pilot-handoff"},
    }
    for agent_id, task_kind in task_kinds.items():
        agent = registry.agent(agent_id)
        assert set(agent.skills) == expected_skills[agent_id]
        ctx = assembler.assemble(
            agent=agent,
            task_kind=task_kind,
            variant=None,
            task={},
            raw={"business": {}, "work": {}},
        )
        for skill, marker in playbooks.items():
            if skill in expected_skills[agent_id]:
                assert f"Playbook {skill}:" in ctx.instructions
                assert marker in ctx.instructions
            else:
                assert f"Playbook {skill}:" not in ctx.instructions
                assert marker not in ctx.instructions
        assert ctx.measured_tokens <= ctx.budget_tokens
        assert ctx.measured_tokens == sum(section["tokens"] for section in ctx.sections)
        assert ctx.instructions in ctx.sections[0]["text"]


def test_missing_registered_playbook_fails_loudly(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    agent = registry.agent("pilot_delivery").model_copy(
        update={"skills": ["pilot-handoff", "not-a-real-playbook"]}
    )
    with pytest.raises(FileNotFoundError, match="not-a-real-playbook"):
        assembler.assemble(
            agent=agent,
            task_kind="pilot.prepare_order",
            variant=None,
            task={},
            raw={"business": {}, "work": {}},
        )
