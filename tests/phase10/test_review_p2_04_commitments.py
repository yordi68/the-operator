"""P2-04: a promise in early message text survives compaction without a structured commitment."""
from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

from operator_agent.context.assembler import ContextAssembler
from operator_agent.core.clock import DeterministicClock
from operator_agent.persistence.db import Database
from operator_agent.registries.store import RegistryStore

START = datetime(2026, 12, 23, 12, tzinfo=UTC)


def _registry(tmp_path):
    clock = DeterministicClock(START)
    db = Database(tmp_path / "registry.sqlite")
    db.migrate()
    registry = RegistryStore(db, clock)
    registry.seed_defaults()
    return db, registry, clock


def test_early_promise_in_message_text_survives_compaction(tmp_path):
    _, registry, clock = _registry(tmp_path)
    assembler = ContextAssembler(None, registry, clock)
    role = registry.agent("prospect_engagement")
    promise = "We promise to send the signed scope summary by Friday."
    messages = [
        {
            "message_id": "msg-000",
            "direction": "outbound",
            "body": promise,
            "sent_at": (START - timedelta(minutes=120)).isoformat(),
            "event_id": "evt-000",
            "action_type": "first_contact",
        }
    ] + [
        {
            "message_id": f"msg-{index:03d}",
            "direction": "inbound" if index % 2 == 0 else "outbound",
            "body": f"filler history item {index} " + ("synthetic context " * 20),
            "sent_at": (START - timedelta(minutes=120 - index)).isoformat(),
            "event_id": f"evt-{index:03d}",
            "action_type": "inbound" if index % 2 == 0 else "reply",
        }
        for index in range(1, 45)
    ]
    raw = {
        "business": {},
        "work": {
            "prospect": {
                "prospect_id": "team-1",
                "company": "Alpha",
                "primary_contact_id": "contact-1",
            },
            "contact": {
                "contact_id": "contact-1",
                "name": "Casey",
                "prospect_id": "team-1",
            },
            "messages": messages,
            "latest_event": {
                "event_id": "evt-044",
                "text": "Can you confirm the scope?",
                "metadata": {},
            },
        },
        "all_prospect_ids": ["team-1"],
    }
    assert "commitments" not in raw["work"]

    reply = assembler.assemble(
        agent=role,
        task_kind="engagement.reply",
        variant="reply",
        task={"purpose": "reply"},
        raw=copy.deepcopy(raw),
    )

    assert reply.trace.compacted is True
    assert "msg-000" in reply.trace.dropped_message_ids
    assert "msg-000" not in {
        m.get("message_id") for m in reply.data["work"]["messages"]
    }
    assert promise in reply.rendered_text
    assert promise in reply.trace.compaction_summary
    assert promise in reply.data["work"]["thread_summary"]
    assert any(item["text"] == promise for item in reply.data["work"]["thread_promises"])
    promise_section = next(s for s in reply.sections if s["name"] == "thread_promises")
    assert promise_section["protected"] is True
    assert promise in promise_section["text"]
