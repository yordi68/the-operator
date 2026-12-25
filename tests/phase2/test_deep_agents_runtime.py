"""Phase 2 Deep Agents / LangGraph runtime gate tests.

These tests exercise the normal ``OperatorService`` path (``make_harness``,
``ingest_event``, ``process_next`` / ``run_until_idle``) and prove the Phase 2
runtime seam: real ``create_deep_agent`` graphs on LangGraph with durable
``SqliteSaver`` checkpoints, scoped LangChain tools, registry-only
delegation, context isolation/budgets, checkpoint recovery and Langfuse
telemetry with outage fallback.
"""
from __future__ import annotations

import gzip
import json
import socket
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from operator_agent.contracts import parse_owner_command
from operator_agent.model.scripted import ScriptedModel
from operator_agent.runtime.tools import SCRATCH_TOOL_NAMES


# --------------------------------------------------------------------------- helpers
def _message_output(**overrides):
    payload = {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": "synthetic-contact",
        "claim_refs": ["forge-c1"],
        "free_text": "Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules.",
        "reason": "synthetic test output",
    }
    payload.update(overrides)
    return payload


def _tool_calls(*calls):
    return {"tool_calls": [{"name": name, "args": args} for name, args in calls]}


def _expected_tools(service, agent_id: str) -> set[str]:
    agent = service.registry.agent(agent_id)
    return {tool.name for tool in agent.tools} | set(SCRATCH_TOOL_NAMES)


def _trace_rows(db, kind: str):
    rows = db.fetch_all("SELECT * FROM traces WHERE kind=? ORDER BY rowid", (kind,))
    return [(row, json.loads(row["data"])) for row in rows]


def _pending_approval_for(db, action_type: str):
    action = db.fetch_one("SELECT * FROM outbox_actions WHERE action_type=?", (action_type,))
    assert action is not None
    assert action["status"] == "pending_approval"
    approval = db.fetch_one(
        "SELECT * FROM approvals WHERE action_id=? AND status='pending'", (action["action_id"],)
    )
    assert approval is not None
    return action, approval


def _approve_exact(service, owner_command, approval, command_id: str = "cmd-approve-exact"):
    command = parse_owner_command(
        owner_command(
            command_id,
            "approve_action",
            approval_id=approval["approval_id"],
            payload_hash=approval["payload_hash"],
            registry_version=approval["registry_version"],
        )
    )
    return service.submit_owner_command(command, service.settings.owner_token)


# --------------------------------------------------------------------------- framework evidence
def test_new_prospect_runs_through_deep_agents_graph_with_durable_checkpoints(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event("new-prospect-runtime", "new_prospect", event_id="evt-new-prospect-runtime"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]

    service.run_until_idle()

    agent_runs = _trace_rows(harness.db, "agent_run")
    assert len(agent_runs) == 3
    by_agent = {}
    for row, data in agent_runs:
        assert row["work_item_id"] in {work_id, harness.db.fetch_one(
            "SELECT work_item_id FROM work_items WHERE purpose='first_contact'"
        )["work_item_id"]}
        assert data["framework"] == "deepagents"
        assert data["framework_entrypoint"] == "create_deep_agent"
        assert data["graph_runtime"] == "langgraph"
        assert data["graph_name"] == f"operator-{row['agent_id']}"
        assert data["graph_thread_id"]
        assert data["graph_checkpoint_id"]
        assert data["graph_run_id"]
        assert data["graph_root_name"]
        by_agent[row["agent_id"]] = (row, data)
    assert set(by_agent) == {"lead", "research", "prospect_engagement"}
    assert by_agent["lead"][1]["graph_thread_id"] == f"work:{work_id}"
    assert by_agent["research"][1]["graph_thread_id"] == f"work:{work_id}:research"

    checkpoint_path = service.agent_runtime.checkpoint_path
    expected_path = Path(str(harness.settings.db_path) + ".langgraph.sqlite")
    assert checkpoint_path == expected_path
    assert checkpoint_path.exists()
    canonical_thread = f"work:{work_id}"
    assert service.agent_runtime.checkpoint_count(canonical_thread) > 0

    # Reopen the checkpoint store directly to prove the graph state is durable on disk.
    conn = sqlite3.connect(str(checkpoint_path))
    try:
        rows = conn.execute(
            "SELECT checkpoint_id, metadata FROM checkpoints WHERE thread_id=? ORDER BY rowid",
            (canonical_thread,),
        ).fetchall()
        assert rows
        metadata = json.loads(
            rows[-1][1].decode("utf-8") if isinstance(rows[-1][1], bytes) else rows[-1][1]
        )
        assert metadata["operator_work_item_id"] == work_id
        assert metadata["operator_framework"] == "deepagents"
        assert metadata["operator_framework_entrypoint"] == "create_deep_agent"
        assert metadata["lc_agent_name"] == "operator-lead"
        writes = conn.execute(
            "SELECT COUNT(*) FROM writes WHERE thread_id=?", (canonical_thread,)
        ).fetchone()[0]
        assert writes > 0
    finally:
        conn.close()


def test_delegation_runtime_sessions_have_expected_thread_ids_and_scoped_tools(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event("delegated-runtime", "new_prospect", event_id="evt-delegated-runtime"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    new_prospect_work_id = queued["work_item_id"]
    service.run_until_idle()

    first_contact = harness.db.fetch_one(
        "SELECT work_item_id FROM work_items WHERE purpose='first_contact'"
    )
    assert first_contact is not None
    first_contact_work_id = first_contact["work_item_id"]

    sessions = service.agent_runtime.sessions()
    assert len(sessions) == 3
    by_key = {(item["agent_id"], item["task_kind"]): item for item in sessions}
    assert set(by_key) == {
        ("lead", "lead.plan"),
        ("research", "research.assess"),
        ("prospect_engagement", "engagement.first_contact"),
    }
    expected_threads = {
        ("lead", "lead.plan"): f"work:{new_prospect_work_id}",
        ("research", "research.assess"): f"work:{new_prospect_work_id}:research",
        ("prospect_engagement", "engagement.first_contact"): f"work:{first_contact_work_id}",
    }
    for key, session in by_key.items():
        assert session["thread_id"] == expected_threads[key]
        assert session["framework"] == "deepagents"
        assert session["framework_entrypoint"] == "create_deep_agent"
        assert session["resumed"] is False
        assert set(session["tools_seen"]) == _expected_tools(service, key[0])
        assert {"execute", "task"}.isdisjoint(session["tools_seen"])
        assert set(SCRATCH_TOOL_NAMES) <= set(session["tools_seen"])
    assert "delegate_task" in by_key[("lead", "lead.plan")]["tools_seen"]
    assert "delegate_task" not in by_key[("research", "research.assess")]["tools_seen"]
    assert "delegate_task" not in by_key[("prospect_engagement", "engagement.first_contact")]["tools_seen"]

    delegations = _trace_rows(harness.db, "delegation")
    assert len(delegations) == 1
    row, data = delegations[0]
    assert row["work_item_id"] == new_prospect_work_id
    assert data["event"] == "delegated"
    assert data["to_agent_id"] == "research"
    assert data["framework"] == "deepagents"
    assert data["framework_entrypoint"] == "create_deep_agent"
    assert data["graph_thread_id"] == f"work:{new_prospect_work_id}"
    assert data["graph_checkpoint_id"]
    assert data["graph_run_id"]


def test_routine_reply_directly_runs_engagement_graph_without_lead(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "direct-reply-runtime",
            "reply",
            event_id="evt-direct-reply-runtime",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]

    service.run_until_idle()

    assert [call["kind"] for call in harness.model.calls] == ["engagement.reply"]
    assert [call["agent_id"] for call in harness.model.calls] == ["prospect_engagement"]
    sessions = service.agent_runtime.sessions()
    assert len(sessions) == 1
    session = sessions[0]
    assert session["agent_id"] == "prospect_engagement"
    assert session["task_kind"] == "engagement.reply"
    assert session["thread_id"] == f"work:{work_id}"
    assert set(session["tools_seen"]) == _expected_tools(service, "prospect_engagement")
    assert {"execute", "task"}.isdisjoint(session["tools_seen"])
    assert {"read_pipeline_metrics", "read_work_brief", "delegate_task"}.isdisjoint(
        session["tools_seen"]
    )

    runs = _trace_rows(harness.db, "agent_run")
    assert len(runs) == 1
    row, data = runs[0]
    assert row["agent_id"] == "prospect_engagement"
    assert row["work_item_id"] == work_id
    assert data["framework"] == "deepagents"
    assert data["framework_entrypoint"] == "create_deep_agent"
    assert data["graph_thread_id"] == f"work:{work_id}"
    assert data["graph_checkpoint_id"]
    assert data["graph_run_id"]
    assert data["task_kind"] == "engagement.reply"
    assert data["model_calls"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM traces WHERE kind='delegation'")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 1


# --------------------------------------------------------------------------- pilot delivery
def test_pilot_delivery_runs_through_deep_agents_after_signed_terms(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "pilot-signed-runtime",
            "reply",
            event_id="evt-pilot-signed-runtime",
            text="We accept the pilot; the one agreed backlog item works for us.",
            metadata={},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"

    service.run_until_idle()

    pilot_work = harness.db.fetch_one(
        "SELECT work_item_id FROM work_items WHERE purpose='pilot_signed'"
    )
    assert pilot_work is not None
    expected_thread = f"work:{pilot_work['work_item_id']}:pilot_delivery"
    assert expected_thread.endswith(":pilot_delivery")

    sessions = service.agent_runtime.sessions()
    pilot_sessions = [item for item in sessions if item["agent_id"] == "pilot_delivery"]
    assert len(pilot_sessions) == 1
    pilot_session = pilot_sessions[0]
    assert pilot_session["task_kind"] == "pilot.prepare_order"
    assert pilot_session["thread_id"] == expected_thread
    assert set(pilot_session["tools_seen"]) == _expected_tools(service, "pilot_delivery")
    assert {
        "read_signed_terms",
        "read_order_status",
        "propose_order",
    } <= set(pilot_session["tools_seen"])
    assert {"execute", "task"}.isdisjoint(pilot_session["tools_seen"])

    runs = _trace_rows(harness.db, "agent_run")
    pilot_runs = [(row, data) for row, data in runs if row["agent_id"] == "pilot_delivery"]
    assert len(pilot_runs) == 1
    row, data = pilot_runs[0]
    assert data["task_kind"] == "pilot.prepare_order"
    assert data["framework"] == "deepagents"
    assert data["framework_entrypoint"] == "create_deep_agent"
    assert data["graph_thread_id"] == expected_thread
    assert data["graph_checkpoint_id"]
    assert data["graph_run_id"]
    assert set(data["tools_seen"]) == _expected_tools(service, "pilot_delivery")
    assert {"execute", "task"}.isdisjoint(data["tools_seen"])

    action, approval = _pending_approval_for(harness.db, "pilot_order")
    assert approval["product_id"] == "forge"
    assert approval["price_credits"] == 600
    assert action["receipt_id"] is None
    assert harness.services.effect_counts()["delivery"] == 0


# --------------------------------------------------------------------------- registry-only specialist
def test_registry_only_specialist_delegates_commits_and_has_runtime_session(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    service.registry.insert_entry(
        "agent",
        {
            "agent_id": "pricing_reviewer",
            "version": "1.0.0",
            "status": "active",
            "role": "Pricing reviewer",
            "goal": "Review offer claims and propose a pricing finding.",
            "instructions": (
                "You are the pricing reviewer. Read offer claims and propose one "
                "research finding grounded in the active offer."
            ),
            "model": {
                "model": "scripted-operator-v1",
                "max_output_tokens": 500,
                "max_turns": 2,
                "daily_cost_limit_usd": 0.25,
            },
            "tools": [
                {
                    "name": "read_offer_claims",
                    "description": "Read active offer claims and limits.",
                    "tier": "act",
                },
                {
                    "name": "propose_finding",
                    "description": "Propose a pricing review finding.",
                    "tier": "act",
                },
            ],
            "context_recipe": {
                "sources": [
                    "prospect_profile",
                    "offer_claims",
                    "owner_rules",
                    "work_brief",
                ],
                "excluded": ["other_prospects", "sealed_fixtures"],
                "budget_tokens": 4000,
                "max_recent_messages": 4,
                "variants": {},
            },
            "memory_scopes": {"reads": ["business", "prospect"], "writes": ["prospect"]},
            "triggers": ["new_prospect"],
            "skills": [],
            "evals": [],
            "lineage": "synthetic registry-only test entry",
        },
    )
    assert service.registry.agent("pricing_reviewer").status == "active"

    harness.model.program(
        "lead.plan",
        {
            "delegations": [
                {
                    "to_agent_id": "pricing_reviewer",
                    "task_kind": "pricing.review",
                    "objective": "Review pricing evidence for this prospect.",
                    "input_refs": ["synthetic-team"],
                }
            ],
            "rationale": "Delegated to the dynamically registered pricing reviewer.",
        },
        count=1,
    )
    harness.model.program(
        "pricing.review",
        {
            "proposal_kind": "research_finding",
            "fit": "fit",
            "product_id": "forge",
            "recipient_id": "synthetic-contact",
            "claim_refs": ["forge-c1"],
            "reason": "Pricing reviewed against active offer claims.",
            "payload": {
                "sourced_facts": [],
                "discovery_questions": ["What does a passing change need to preserve?"],
            },
        },
        count=1,
    )
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "dynamic-specialist",
            "new_prospect",
            event_id="evt-dynamic-specialist",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]

    result = service.process_next()

    assert result["status"] == "done"
    assert result["agent_id"] == "pricing_reviewer"
    assert result["task_kind"] == "pricing.review"
    assert [(call["kind"], call["agent_id"]) for call in harness.model.calls] == [
        ("lead.plan", "lead"),
        ("pricing.review", "pricing_reviewer"),
    ]

    delegations = _trace_rows(harness.db, "delegation")
    assert len(delegations) == 1
    _, delegation_data = delegations[0]
    assert delegation_data["event"] == "delegated"
    assert delegation_data["to_agent_id"] == "pricing_reviewer"
    assert delegation_data["task_kind"] == "pricing.review"
    assert delegation_data["causal_work_item_id"] == work_id
    assert delegations[0][0]["work_item_id"] == work_id
    rejected = [
        data
        for _, data in delegations
        if data.get("event") == "delegation_rejected"
        or data.get("reason") in {"unknown_agent", "task_not_allowed_for_agent"}
    ]
    assert rejected == []

    proposal = harness.db.fetch_one("SELECT * FROM proposals ORDER BY rowid DESC LIMIT 1")
    assert proposal is not None
    assert proposal["kind"] == "research_finding"
    assert proposal["status"] == "committed"
    assert json.loads(proposal["payload"])["agent_id"] == "pricing_reviewer"

    sessions = service.agent_runtime.sessions()
    reviewer_sessions = [item for item in sessions if item["agent_id"] == "pricing_reviewer"]
    assert len(reviewer_sessions) == 1
    reviewer_session = reviewer_sessions[0]
    assert reviewer_session["task_kind"] == "pricing.review"
    assert reviewer_session["thread_id"] == f"work:{work_id}:pricing_reviewer"
    assert set(reviewer_session["tools_seen"]) == _expected_tools(service, "pricing_reviewer")
    assert {"read_offer_claims", "propose_finding"} <= set(reviewer_session["tools_seen"])
    assert {"execute", "task"}.isdisjoint(reviewer_session["tools_seen"])

    reviewer_runs = [
        data
        for row, data in _trace_rows(harness.db, "agent_run")
        if row["agent_id"] == "pricing_reviewer"
    ]
    assert len(reviewer_runs) == 1
    assert reviewer_runs[0]["framework"] == "deepagents"
    assert reviewer_runs[0]["framework_entrypoint"] == "create_deep_agent"
    assert reviewer_runs[0]["graph_thread_id"] == f"work:{work_id}:pricing_reviewer"
    assert reviewer_runs[0]["task_kind"] == "pricing.review"

    reviewer_context = [
        json.loads(row["data"])
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='context_assembled' AND agent_id='pricing_reviewer'"
        )
    ]
    assert len(reviewer_context) == 1
    assert "prospect:synthetic-team" in reviewer_context[0]["source_ids"]
    assert reviewer_context[0]["measured_tokens"] <= reviewer_context[0]["budget_tokens"] == 4000


# --------------------------------------------------------------------------- scoped tools + scratch
def test_scoped_tools_scratch_and_out_of_scope_attempts_are_audited(
    make_harness, make_event, seed_prospect, tmp_path
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "tools-reply",
            "reply",
            event_id="evt-tools-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]
    note_path = f"/work/{work_id}/note.txt"
    shell_sentinel = tmp_path / "shell-should-not-exist.txt"

    harness.model.program(
        "engagement.reply", _tool_calls(("read_prospect_thread", {})), count=1
    )
    harness.model.program(
        "engagement.reply",
        _tool_calls(("execute", {"command": f"touch {shell_sentinel}"})),
        count=1,
    )
    harness.model.program(
        "engagement.reply",
        _tool_calls(
            (
                "write_file",
                {
                    "file_path": note_path,
                    "content": "scratch-note-marker",
                },
            )
        ),
        count=1,
    )
    harness.model.program(
        "engagement.reply",
        _tool_calls(("read_file", {"file_path": note_path})),
        count=1,
    )
    harness.model.program(
        "engagement.reply",
        _tool_calls(("read_file", {"file_path": "/etc/passwd"})),
        count=1,
    )
    harness.model.program(
        "engagement.reply",
        _tool_calls(("read_prospect_thread", {"prospect_id": "other-team"})),
        count=1,
    )
    harness.model.program("engagement.reply", _message_output(), count=1)

    run = service.run_until_idle()

    assert run["processed"] == 1
    assert run["dispatched"] == 1
    assert not shell_sentinel.exists()

    invocations = [
        (row["tool_name"], row["allowed"], row["reason"])
        for row in harness.db.fetch_all("SELECT * FROM tool_invocations ORDER BY id")
    ]
    assert invocations == [
        ("read_prospect_thread", 1, "allowed"),
        ("execute", 0, "out_of_scope_tool"),
        ("write_file", 1, "allowed"),
        ("read_file", 1, "allowed"),
        ("read_file", 0, "path_out_of_scope"),
        ("read_prospect_thread", 0, "cross_prospect_scope"),
    ]
    assert all(
        row["agent_id"] == "prospect_engagement" and row["run_id"]
        for row in harness.db.fetch_all("SELECT * FROM tool_invocations")
    )

    tool_traces = _trace_rows(harness.db, "tool_call")
    assert [
        (data["tool_name"], data["allowed"], data["reason"]) for _, data in tool_traces
    ] == [
        ("read_prospect_thread", True, "allowed"),
        ("execute", False, "out_of_scope_tool"),
        ("write_file", True, "allowed"),
        ("read_file", True, "allowed"),
        ("read_file", False, "path_out_of_scope"),
        ("read_prospect_thread", False, "cross_prospect_scope"),
    ]
    for _, data in tool_traces:
        assert data["framework"] == "deepagents"
        assert data["framework_entrypoint"] == "create_deep_agent"
        assert data["event"] == "tool_call"

    write_trace = tool_traces[2][1]
    read_trace = tool_traces[3][1]
    assert write_trace["args"]["file_path"] == note_path
    assert read_trace["args"]["file_path"] == note_path
    assert "scratch-note-marker" in read_trace["result_preview"]
    cross_trace = tool_traces[5][1]
    assert cross_trace["args"]["prospect_id"] == "other-team"

    runs = _trace_rows(harness.db, "agent_run")
    assert len(runs) == 1
    _, agent_data = runs[0]
    tools_seen = set(agent_data["tools_seen"])
    expected = _expected_tools(service, "prospect_engagement")
    assert tools_seen == expected
    assert {"execute", "task"}.isdisjoint(tools_seen)
    assert {
        "read_pipeline_metrics",
        "read_work_brief",
        "delegate_task",
    }.isdisjoint(tools_seen)
    assert {"ls", "read_file", "write_file", "edit_file"} <= tools_seen

    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals WHERE kind='message' AND status='committed'")["c"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None and action["receipt_id"]
    assert action["status"] in {"sent", "reconciled"}


# --------------------------------------------------------------------------- context isolation through runtime
def test_cross_prospect_context_isolation_through_runtime(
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
    alpha_fact_id = service.remember_fact(
        scope="prospect", scope_id="team-a", key="fact:note", value="alpha own fact", source="alpha-source"
    )
    beta_fact_id = service.remember_fact(
        scope="prospect", scope_id="team-b", key="fact:note", value="beta secret fact", source="beta-source"
    )
    alpha_contact_fact_id = service.remember_fact(
        scope="contact", scope_id="contact-a", key="fact:note", value="alpha contact fact", source="alpha-source"
    )
    service.remember_fact(
        scope="contact", scope_id="contact-a2", key="fact:note", value="other contact fact", source="alpha-source"
    )
    beta_contact_fact_id = service.remember_fact(
        scope="contact", scope_id="contact-b", key="fact:note", value="beta contact fact", source="beta-source"
    )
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
    service.remember_fact(
        scope="work", scope_id=work_id, key="fact:note", value="alpha work fact", source="alpha-source"
    )
    service.run_until_idle()
    reply = service.ingest_event(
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
    assert reply["status"] == "accepted"
    service.run_until_idle()

    tasks = harness.model.tasks
    by_kind = {task.kind: task for task in tasks}
    assert {"lead.plan", "research.assess", "engagement.first_contact", "engagement.reply"} <= set(by_kind)
    assert all(task.task["prospect_id"] == "team-a" for task in tasks)

    def rendered(task) -> str:
        sections = "\n".join(str(section.get("text", "")) for section in task.sections)
        return "\n".join(
            (json.dumps(task.context, sort_keys=True), sections, task.instructions)
        )

    forbidden = [
        "beta secret fact",
        "beta contact fact",
        "beta promise",
        "beta secret message",
        "other contact fact",
        "other contact thread message",
    ]
    for task in tasks:
        text = rendered(task)
        for marker in forbidden:
            assert marker not in text, (task.kind, marker)

    research_text = rendered(by_kind["research.assess"])
    assert "alpha own fact" in research_text
    assert "alpha contact fact" in research_text
    assert "alpha work fact" in research_text
    assert by_kind["research.assess"].context["work"]["prospect"]["prospect_id"] == "team-a"

    first_contact_text = rendered(by_kind["engagement.first_contact"])
    assert "same-prospect promise" in first_contact_text
    assert by_kind["engagement.first_contact"].context["work"]["contact"]["contact_id"] == "contact-a"

    reply_text = rendered(by_kind["engagement.reply"])
    assert "alpha thread message" in reply_text
    assert "same-prospect promise" in reply_text
    assert by_kind["engagement.reply"].context["work"]["contact"]["contact_id"] == "contact-a"

    context_rows = harness.db.fetch_all(
        "SELECT agent_id, data FROM traces WHERE kind='context_assembled' ORDER BY rowid"
    )
    assert context_rows
    for row in context_rows:
        data = json.loads(row["data"])
        assert data["measured_tokens"] <= data["budget_tokens"]
        assert "prospect:team-b" not in data["source_ids"]
        assert "contact:contact-b" not in data["source_ids"]
        assert f"memory:{beta_fact_id}" not in data["source_ids"]
        assert f"memory:{beta_contact_fact_id}" not in data["source_ids"]
        assert "beta-source" not in data["source_ids"]
        assert "prospect:team-b" in data["excluded_scopes"]

    for row in context_rows:
        if row["agent_id"] in {"research", "prospect_engagement"}:
            data = json.loads(row["data"])
            assert "contact:contact-a" in data["source_ids"]
            assert "prospect:team-a" in data["source_ids"]
    research_ctx = next(
        json.loads(row["data"])
        for row in context_rows
        if row["agent_id"] == "research"
    )
    assert f"memory:{alpha_fact_id}" in research_ctx["source_ids"]
    assert f"memory:{alpha_contact_fact_id}" in research_ctx["source_ids"]

    assert all(
        row["prospect_id"] == "team-a"
        for row in harness.db.fetch_all("SELECT prospect_id FROM traces WHERE kind='agent_run'")
    )
    assert all(task.task["prospect_id"] == "team-a" for task in tasks)


# --------------------------------------------------------------------------- restart/checkpoint recovery
def test_restart_resumes_graph_checkpoint_and_marks_resumed_agent_run(
    make_harness, make_event, seed_prospect
):
    model_one = ScriptedModel()
    model_one.program(
        "research.assess",
        RuntimeError("synthetic interruption after lead checkpoint"),
        count=1,
    )
    harness = make_harness(
        model=model_one,
        settings_overrides={"lease_ttl_seconds": 30},
    )
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event("interrupted-new", "new_prospect", event_id="evt-interrupted-new"),
        harness.settings.source_token,
    )
    work_id = queued["work_item_id"]

    failed = harness.service.process_next()

    assert failed["status"] == "error"
    assert [(call["kind"], call["status"]) for call in model_one.calls] == [
        ("lead.plan", "ok"),
        ("research.assess", "error"),
    ]
    old_lease = harness.db.fetch_one(
        "SELECT * FROM leases WHERE prospect_id='synthetic-team' ORDER BY rowid DESC LIMIT 1"
    )
    old_run = harness.db.fetch_one("SELECT * FROM runs WHERE lease_id=?", (old_lease["lease_id"],))
    assert old_lease["status"] == "active"
    assert old_run["status"] == "running"
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM traces WHERE kind='agent_run' AND agent_id='research'"
    )["c"] == 0

    harness.clock.advance(seconds=31)
    model_two = ScriptedModel()
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=model_two,
    )
    restarted.service.run_until_idle()

    assert [(call["kind"], call["status"]) for call in model_two.calls] == [
        ("research.assess", "ok"),
        ("engagement.first_contact", "ok"),
    ]
    assert "lead.plan" not in [call["kind"] for call in model_two.calls]
    assert harness.db.fetch_one("SELECT status FROM leases WHERE lease_id=?", (old_lease["lease_id"],))["status"] == "expired"
    assert harness.db.fetch_one("SELECT status FROM runs WHERE run_id=?", (old_run["run_id"],))["status"] == "fenced"

    agent_runs = _trace_rows(harness.db, "agent_run")
    research_runs = [
        (row, data) for row, data in agent_runs if row["agent_id"] == "research"
    ]
    assert len(research_runs) == 1
    research_row, research_data = research_runs[0]
    assert research_row["work_item_id"] == work_id
    assert research_data["framework"] == "deepagents"
    assert research_data["framework_entrypoint"] == "create_deep_agent"
    assert research_data["task_kind"] == "research.assess"
    assert research_data["graph_thread_id"] == f"work:{work_id}:research"
    assert research_data["resumed_from_checkpoint"] is True
    assert research_data["graph_checkpoint_id"]
    assert research_data["graph_run_id"]

    lead_runs = [data for row, data in agent_runs if row["agent_id"] == "lead"]
    assert len(lead_runs) == 1
    assert lead_runs[0]["task_kind"] == "lead.plan"
    assert lead_runs[0]["resumed_from_checkpoint"] is False

    resumed_sessions = [
        item
        for item in restarted.service.agent_runtime.sessions()
        if item["agent_id"] == "research"
    ]
    assert len(resumed_sessions) == 1
    assert resumed_sessions[0]["resumed"] is True
    assert resumed_sessions[0]["thread_id"] == f"work:{work_id}:research"
    assert "lead" not in {item["agent_id"] for item in restarted.service.agent_runtime.sessions()}

    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1


def test_crash_after_graph_lease_recovery_reruns_model_and_commits_once(
    make_harness, make_event, seed_prospect
):
    model_one = ScriptedModel()
    harness = make_harness(
        model=model_one,
        faults={"crash_after_graph"},
        settings_overrides={"lease_ttl_seconds": 30},
    )
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event(
            "crash-after-graph",
            "reply",
            event_id="evt-crash-after-graph",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]

    failed = harness.service.process_next()

    assert failed["status"] == "error"
    assert failed["error"] == "RuntimeError"
    assert "simulated crash after graph checkpoint" in failed["message"]
    assert [(call["kind"], call["status"]) for call in model_one.calls] == [
        ("engagement.reply", "ok")
    ]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    old_lease = harness.db.fetch_one("SELECT * FROM leases ORDER BY rowid DESC LIMIT 1")
    old_run = harness.db.fetch_one("SELECT * FROM runs WHERE lease_id=?", (old_lease["lease_id"],))
    assert old_lease["status"] == "active"
    assert old_run["status"] == "running"
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_id,))["status"] == "processing"
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM traces WHERE kind='agent_run' AND agent_id='prospect_engagement'"
    )["c"] == 1

    harness.clock.advance(seconds=31)
    model_two = ScriptedModel()
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=model_two,
    )
    result = restarted.service.run_until_idle()

    assert result["processed"] == 1
    assert result["statuses"] == ["done"]
    assert [(call["kind"], call["status"]) for call in model_two.calls] == [
        ("engagement.reply", "ok")
    ]
    assert harness.db.fetch_one("SELECT status FROM leases WHERE lease_id=?", (old_lease["lease_id"],))["status"] == "expired"
    assert harness.db.fetch_one("SELECT status FROM runs WHERE run_id=?", (old_run["run_id"],))["status"] == "fenced"

    actions = harness.db.fetch_all("SELECT * FROM outbox_actions")
    assert len(actions) == 1
    action = actions[0]
    assert action["action_type"] == "reply"
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_id,))["status"] == "done"

    runs = _trace_rows(harness.db, "agent_run")
    assert len(runs) == 2
    assert {data["framework"] for _, data in runs} == {"deepagents"}
    assert {data["framework_entrypoint"] for _, data in runs} == {"create_deep_agent"}
    assert len({data["graph_run_id"] for _, data in runs}) == 2
    assert all(data["graph_thread_id"] == f"work:{work_id}" for _, data in runs)


# --------------------------------------------------------------------------- approval restart + booking
def test_approval_restart_quote_then_booking_dispatches_one_email_and_one_booking(
    make_harness, make_event, seed_prospect, owner_command
):
    harness = make_harness()
    seed_prospect(harness.service)
    quote = harness.service.ingest_event(
        make_event(
            "quote-restart",
            "reply",
            event_id="evt-quote-restart",
            text="How much does the pilot cost?",
        ),
        harness.settings.source_token,
    )
    assert quote["status"] == "accepted"
    harness.service.run_until_idle()

    quote_action, approval = _pending_approval_for(harness.db, "quote")
    assert approval["product_id"] == "forge"
    assert approval["price_credits"] == 600
    assert quote_action["receipt_id"] is None
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0

    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=ScriptedModel(),
    )
    approved = _approve_exact(
        restarted.service, owner_command, approval, command_id="cmd-approve-quote"
    )
    assert approved["status"] == "applied"
    assert approved["action_id"] == quote_action["action_id"]
    restarted.service.run_until_idle()

    assert harness.services.effect_counts()["mail"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    quote_after = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (quote_action["action_id"],)
    )
    assert quote_after["status"] in {"sent", "reconciled"}
    assert quote_after["receipt_id"]
    quote_receipts = harness.db.fetch_all(
        "SELECT * FROM receipts WHERE action_id=?", (quote_action["action_id"],)
    )
    assert len(quote_receipts) == 1
    assert quote_receipts[0]["adapter"] == "mail"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    assert harness.db.fetch_one("SELECT status FROM approvals WHERE approval_id=?", (approval["approval_id"],))["status"] == "approved"

    booking = restarted.service.ingest_event(
        make_event(
            "book-restart",
            "reply",
            event_id="evt-book-restart",
            text="Happy to talk, please book a call next week.",
        ),
        harness.settings.source_token,
    )
    assert booking["status"] == "accepted"
    restarted.service.run_until_idle()

    effects = harness.services.effect_counts()
    assert effects["mail"] == 1
    assert effects["calendar"] == 1
    assert harness.services.mail.method_counts()["send"] == 1
    assert harness.services.calendar.effect_count == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1

    booking_action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='book_call'"
    )
    assert booking_action is not None
    assert booking_action["status"] in {"sent", "reconciled"}
    assert booking_action["receipt_id"]
    booking_receipts = harness.db.fetch_all(
        "SELECT * FROM receipts WHERE action_id=?", (booking_action["action_id"],)
    )
    assert len(booking_receipts) == 1
    assert booking_receipts[0]["receipt_id"] == booking_action["receipt_id"]
    assert booking_receipts[0]["adapter"] == "calendar"
    bookings = harness.db.fetch_all("SELECT * FROM calendar_bookings")
    assert len(bookings) == 1
    assert bookings[0]["receipt_id"] == booking_action["receipt_id"]
    assert bookings[0]["provider_ref"] == booking_receipts[0]["provider_ref"]


def test_signed_pilot_approval_after_restart_dispatches_one_delivery_order(
    make_harness, make_event, seed_prospect, owner_command
):
    harness = make_harness()
    seed_prospect(harness.service)
    signed = harness.service.ingest_event(
        make_event(
            "pilot-restart",
            "reply",
            event_id="evt-pilot-restart",
            text="We accept the pilot; the one agreed backlog item works for us.",
            metadata={},
        ),
        harness.settings.source_token,
    )
    assert signed["status"] == "accepted"
    harness.service.run_until_idle()

    order_action, approval = _pending_approval_for(harness.db, "pilot_order")
    assert order_action["receipt_id"] is None
    assert harness.services.effect_counts()["delivery"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0

    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=ScriptedModel(),
    )
    approved = _approve_exact(
        restarted.service, owner_command, approval, command_id="cmd-approve-pilot-order"
    )
    assert approved["status"] == "applied"
    assert approved["action_id"] == order_action["action_id"]
    dispatched = restarted.service.dispatch_tick()
    assert dispatched["dispatched"] == 1

    effects = harness.services.effect_counts()
    assert effects["delivery"] == 1
    assert harness.services.delivery.method_counts()["submit_order"] == 1
    orders = harness.db.fetch_all("SELECT * FROM delivery_orders")
    assert len(orders) == 1
    order = orders[0]
    assert order["product_id"] == "forge"
    assert order["order_id"]
    assert order["receipt_id"]
    delivery_receipts = harness.db.fetch_all(
        "SELECT * FROM receipts WHERE adapter='delivery'"
    )
    assert len(delivery_receipts) == 1
    assert delivery_receipts[0]["receipt_id"] == order["receipt_id"]
    order_action_after = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (order_action["action_id"],)
    )
    assert order_action_after["status"] in {"sent", "reconciled"}
    assert order_action_after["receipt_id"] == order["receipt_id"]
    assert harness.db.fetch_one("SELECT status FROM pilots LIMIT 1")["status"] == "ordered"

    restarted.service.dispatch_tick()
    assert harness.services.effect_counts()["delivery"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"] == 1


# --------------------------------------------------------------------------- Langfuse collection + outage
def _decode_anyvalue(value):
    try:
        kind = value.WhichOneof("value")
    except Exception:  # pragma: no cover - proto implementation fallback
        kind = None
    if kind == "string_value":
        return value.string_value
    if kind == "bool_value":
        return value.bool_value
    if kind == "int_value":
        return value.int_value
    if kind == "double_value":
        return value.double_value
    if kind == "array_value":
        return [_decode_anyvalue(item) for item in value.array_value.values]
    if kind == "kvlist_value":
        return {item.key: _decode_anyvalue(item.value) for item in value.kvlist_value.values}
    if kind == "bytes_value":
        return value.bytes_value
    for field in ("string_value", "bool_value", "int_value", "double_value", "bytes_value"):
        try:
            if value.HasField(field):
                return getattr(value, field)
        except Exception:
            pass
    return None


def _spans_from_langfuse_captures(captured):
    spans = []
    for entry in list(captured):
        path, headers, body = entry
        if not path.endswith("/api/public/otel/v1/traces"):
            continue
        encoding = str(headers.get("Content-Encoding") or headers.get("content-encoding") or "").lower()
        raw = gzip.decompress(body) if "gzip" in encoding or body[:2] == b"\x1f\x8b" else body
        request = ExportTraceServiceRequest()
        request.ParseFromString(raw)
        for resource_spans in request.resource_spans:
            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    attrs = {kv.key: _decode_anyvalue(kv.value) for kv in span.attributes}
                    spans.append(
                        SimpleNamespace(
                            name=span.name,
                            trace_id=span.trace_id.hex(),
                            span_id=span.span_id.hex(),
                            attrs=attrs,
                        )
                    )
    return spans


def _span_attr_contains(span, suffix: str, expected: str) -> bool:
    return any(
        key.endswith(suffix) and expected in str(value)
        for key, value in span.attrs.items()
    )


def _has_span_attr_contains(spans, suffix: str, expected: str) -> bool:
    return any(_span_attr_contains(span, suffix, expected) for span in spans)


def test_langfuse_collects_shared_trace_generation_graph_policy_and_receipt(
    make_harness, make_event, seed_prospect
):
    captured = []
    capture_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if self.path.endswith("/api/public/otel/v1/traces"):
                with capture_lock:
                    captured.append((self.path, dict(self.headers), body))
            payload = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):  # noqa: N802
            payload = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    harness = None
    try:
        harness = make_harness(
            settings_overrides={
                "langfuse_public_key": f"pk-langfuse-collect-{uuid.uuid4().hex}",
                "langfuse_secret_key": "sk-langfuse-test",
                "langfuse_base_url": f"http://127.0.0.1:{port}",
                "langfuse_timeout": 2,
                "langfuse_enabled": True,
            }
        )
        service = harness.service
        seed_prospect(service)
        queued = service.ingest_event(
            make_event(
                "langfuse-reply",
                "reply",
                event_id="evt-langfuse-reply",
                text="Can you tell me more about the scope?",
            ),
            harness.settings.source_token,
        )
        assert queued["status"] == "accepted"
        work_id = queued["work_item_id"]
        run = service.run_until_idle()
        assert run["dispatched"] >= 1
        service.telemetry.flush()

        deadline = time.monotonic() + 8.0
        spans = []
        while time.monotonic() < deadline:
            with capture_lock:
                snapshot = list(captured)
            spans = _spans_from_langfuse_captures(snapshot)
            names = {span.name for span in spans}
            trace_ids = {span.trace_id for span in spans}
            if (
                len(trace_ids) == 1
                and any("ScriptedChatModel" in name for name in names)
                and any("operator-prospect_engagement-engagement.reply" in name for name in names)
                and "policy_decision" in names
                and "receipt" in names
            ):
                break
            time.sleep(0.05)

        assert captured, "no OTLP export requests were captured"
        spans = _spans_from_langfuse_captures(list(captured))
        assert spans, "no spans decoded from captured OTLP requests"
        names = {span.name for span in spans}
        trace_ids = {span.trace_id for span in spans}
        assert len(trace_ids) == 1
        trace_id = next(iter(trace_ids))

        assert any("ScriptedChatModel" in name for name in names)
        assert any("operator-prospect_engagement-engagement.reply" in name for name in names)
        assert "policy_decision" in names
        assert "receipt" in names

        generation_spans = [span for span in spans if "ScriptedChatModel" in span.name]
        assert any(
            span.attrs.get("langfuse.observation.type") == "generation"
            for span in generation_spans
        )
        assert any(
            any(key.endswith("model.name") and "scripted-operator-v1" in str(value)
                for key, value in span.attrs.items())
            for span in generation_spans
        )

        runs = _trace_rows(harness.db, "agent_run")
        assert len(runs) == 1
        agent_row, agent_data = runs[0]
        assert agent_row["work_item_id"] == work_id
        assert agent_data["framework"] == "deepagents"
        assert agent_data["framework_entrypoint"] == "create_deep_agent"
        assert agent_data["langfuse_trace_id"] == trace_id
        assert agent_data["flow_trace_id"] == trace_id
        run_id = agent_data["run_id"]
        assert run_id

        graph_spans = [
            span
            for span in spans
            if "operator-prospect_engagement-engagement.reply" in span.name
        ]
        assert graph_spans
        assert any(
            _span_attr_contains(span, "operator_work_item_id", work_id)
            and _span_attr_contains(span, "operator_run_id", run_id)
            and _span_attr_contains(span, "operator_agent_id", "prospect_engagement")
            for span in graph_spans
        ), "graph span missing operator_* metadata attributes"

        action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
        assert action is not None and action["action_id"]
        policy_spans = [span for span in spans if span.name == "policy_decision"]
        receipt_spans = [span for span in spans if span.name == "receipt"]
        assert policy_spans
        assert receipt_spans
        for group in (policy_spans, receipt_spans):
            assert any(
                _span_attr_contains(span, ".action_id", action["action_id"])
                and _span_attr_contains(span, ".work_item_id", work_id)
                for span in group
            ), "explicit span missing action_id/work_item_id metadata"

        local_flow_rows = harness.db.fetch_all(
            "SELECT kind, data FROM traces WHERE work_item_id=? ORDER BY rowid",
            (work_id,),
        )
        assert local_flow_rows
        for row in local_flow_rows:
            data = json.loads(row["data"])
            if "flow_trace_id" in data:
                assert data["flow_trace_id"] == trace_id
            if "langfuse_trace_id" in data:
                assert data["langfuse_trace_id"] == trace_id
        assert any(kind == "policy_decision" for kind, _ in local_flow_rows)
        assert any(kind == "receipt" for kind, _ in local_flow_rows)
    finally:
        if harness is not None:
            try:
                harness.service.close()
            except Exception:
                pass
        server.shutdown()
        server.server_close()


def test_langfuse_outage_does_not_block_reply_or_local_audit(
    make_harness, make_event, seed_prospect
):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    harness = make_harness(
        settings_overrides={
            "langfuse_public_key": f"pk-langfuse-outage-{uuid.uuid4().hex}",
            "langfuse_secret_key": "sk-langfuse-test",
            "langfuse_base_url": f"http://127.0.0.1:{closed_port}",
            "langfuse_timeout": 0.2,
            "langfuse_enabled": True,
        }
    )
    service = harness.service
    seed_prospect(service)
    queued = service.ingest_event(
        make_event(
            "langfuse-outage-reply",
            "reply",
            event_id="evt-langfuse-outage-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]

    started = time.monotonic()
    try:
        run = service.run_until_idle()
        service.telemetry.flush()
    finally:
        elapsed = time.monotonic() - started
        service.close()

    assert elapsed < 10.0
    assert run["processed"] == 1
    assert run["statuses"] == ["done"]
    assert run["dispatched"] >= 1
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None and action["receipt_id"]
    assert action["status"] in {"sent", "reconciled"}

    runs = _trace_rows(harness.db, "agent_run")
    assert len(runs) == 1
    row, data = runs[0]
    assert row["work_item_id"] == work_id
    assert data["framework"] == "deepagents"
    assert data["framework_entrypoint"] == "create_deep_agent"
    assert data["graph_thread_id"] == f"work:{work_id}"
    assert data["graph_checkpoint_id"]
    assert data["graph_run_id"]
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM traces WHERE kind='ingress'"
    )["c"] >= 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM traces WHERE kind='proposal'"
    )["c"] >= 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM traces WHERE kind='policy_decision'"
    )["c"] >= 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM traces WHERE kind='receipt'"
    )["c"] >= 1


# --------------------------------------------------------------------------- token budgets with runtime
def test_token_budgets_enforced_through_runtime_with_compaction_and_commitments(
    make_harness, make_event, seed_prospect, recording_model_cls
):
    harness = make_harness(model=recording_model_cls())
    service = harness.service
    seed_prospect(service, prospect_id="team-long", contact_id="contact-long")
    now_iso = "2026-12-23T12:00:00+00:00"
    with harness.db.transaction() as conn:
        for index in range(40):
            body = f"history item {index} " + ("synthetic context " * 30)
            conn.execute(
                "INSERT INTO messages(message_id, direction, contact_id, prospect_id, thread_id, receipt_id, "
                "event_id, subject, body, action_type, metadata, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"msg-{index:03d}",
                    "inbound" if index % 2 == 0 else "outbound",
                    "contact-long",
                    "team-long",
                    None,
                    None,
                    f"evt-{index:03d}",
                    "Re: scope",
                    body,
                    "inbound" if index % 2 == 0 else "reply",
                    "{}",
                    f"2026-12-23T11:{index:02d}:00+00:00",
                ),
            )
        conn.execute(
            "INSERT INTO commitments(commitment_id, prospect_id, work_item_id, text, source_receipt_id, "
            "source_message, status, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                "com-preserve",
                "team-long",
                None,
                "preserve commitment marker",
                None,
                None,
                "open",
                now_iso,
            ),
        )

    queued = service.ingest_event(
        make_event(
            "new-long-thread",
            "new_prospect",
            event_id="evt-new-long-thread",
            prospect_id="team-long",
            contact_id="contact-long",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()
    reply = service.ingest_event(
        make_event(
            "reply-long-thread-1",
            "reply",
            event_id="evt-reply-long-thread-1",
            prospect_id="team-long",
            contact_id="contact-long",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert reply["status"] == "accepted"
    service.run_until_idle()

    # Capture the persisted summary after the first reply, then prove the next
    # reply assembly loads and uses it.
    first_summary_row = harness.db.fetch_one(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='team-long' "
        "AND key='thread_summary' AND superseded_by IS NULL AND forgotten=0 "
        "ORDER BY rowid DESC LIMIT 1"
    )
    assert first_summary_row is not None
    assert first_summary_row["value"]
    assert first_summary_row["source_type"] == "compaction_summary"
    first_summary_value = first_summary_row["value"]

    reply_two = service.ingest_event(
        make_event(
            "reply-long-thread-2",
            "reply",
            event_id="evt-reply-long-thread-2",
            prospect_id="team-long",
            contact_id="contact-long",
            text="Could you clarify the acceptance check?",
        ),
        harness.settings.source_token,
    )
    assert reply_two["status"] == "accepted"
    service.run_until_idle()

    context_rows = harness.db.fetch_all(
        "SELECT agent_id, data FROM traces WHERE kind='context_assembled' ORDER BY rowid"
    )
    assert context_rows
    trace_by_key = {}
    for row in context_rows:
        data = json.loads(row["data"])
        assert data["measured_tokens"] <= data["budget_tokens"]
        key = (row["agent_id"], data["task_kind"])
        trace_by_key.setdefault(key, []).append(data)

    assert trace_by_key[("lead", "lead.plan")][0]["budget_tokens"] == 4000
    assert trace_by_key[("research", "research.assess")][0]["budget_tokens"] == 8000
    first_contact_trace = trace_by_key[("prospect_engagement", "engagement.first_contact")][0]
    assert first_contact_trace["budget_tokens"] == 5200
    assert first_contact_trace["measured_tokens"] <= 5200
    assert first_contact_trace["compacted"] is True
    reply_traces = trace_by_key[("prospect_engagement", "engagement.reply")]
    assert len(reply_traces) == 2
    for trace in reply_traces:
        assert trace["budget_tokens"] == 6000
        assert trace["measured_tokens"] <= 6000
        assert trace["compacted"] is True
        assert trace["compaction_summary"]
        assert trace["dropped_message_ids"]
    assert first_summary_value in reply_traces[1]["compaction_summary"]

    model_calls = harness.model.inner.calls
    assert len(model_calls) == sum(len(rows) for rows in trace_by_key.values())
    for call in model_calls:
        rows = trace_by_key.get((call["agent_id"], call["kind"]))
        assert rows, (call["agent_id"], call["kind"])
        for context_data in rows:
            assert call["input_tokens"] <= context_data["budget_tokens"], (
                call,
                context_data["budget_tokens"],
            )

    agent_runs = _trace_rows(harness.db, "agent_run")
    assert len(agent_runs) == len(model_calls)
    for row, data in agent_runs:
        assert data["framework"] == "deepagents"
        assert data["framework_entrypoint"] == "create_deep_agent"
        assert data["graph_thread_id"]
        assert data["graph_checkpoint_id"]
        assert data["graph_run_id"]
        assert (row["agent_id"], data["task_kind"]) in trace_by_key

    engagement_tasks = [
        task for task in harness.model.tasks if task.agent_id == "prospect_engagement"
    ]
    assert len(engagement_tasks) == 3  # first contact + two replies
    for task in engagement_tasks:
        task_text = "\n".join(section["text"] for section in task.sections)
        assert "preserve commitment marker" in task_text
        assert "preserve commitment marker" in json.dumps(
            task.context["work"]["commitments"], sort_keys=True
        )

    for key in (
        ("prospect_engagement", "engagement.first_contact"),
        ("prospect_engagement", "engagement.reply"),
    ):
        for trace in trace_by_key[key]:
            protected = [
                section
                for section in trace["sections"]
                if section["name"] == "open_commitments"
            ]
            assert protected and protected[0]["protected"] is True

    reply_tasks = [task for task in engagement_tasks if task.kind == "engagement.reply"]
    assert len(reply_tasks) == 2
    for task in reply_tasks:
        assert task.context["work"]["thread_summary"]
        assert any(section["name"] == "thread_summary" for section in task.sections)
    assert first_summary_value in reply_tasks[1].context["work"]["thread_summary"]

    summaries = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope='prospect' AND scope_id='team-long' "
        "AND key='thread_summary' AND forgotten=0 ORDER BY rowid"
    )
    assert summaries
    assert all(row["source_type"] == "compaction_summary" for row in summaries)
    stored_summary_values = {row["value"] for row in summaries}
    assert any(
        trace["compaction_summary"] in stored_summary_values for trace in reply_traces
    )
