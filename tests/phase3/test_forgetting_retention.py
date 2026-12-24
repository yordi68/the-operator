"""Phase 3 forgetting/retention across memory, audit, exports and graph checkpoints."""
from __future__ import annotations

import json
from types import SimpleNamespace

from operator_agent.contracts import parse_owner_command


def _forget(service, *, scope, scope_id, command_id, reason="verified_forget_request"):
    command = parse_owner_command(
        {
            "command_id": command_id,
            "type": "forget_subject",
            "issued_at": service._now().isoformat(),
            "scope": scope,
            "scope_id": scope_id,
            "reason": reason,
        }
    )
    return service.submit_owner_command(command, service.settings.owner_token)


def _all_sqlite_bytes(root):
    return b"\n".join(
        path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and (path.suffix.startswith(".sqlite") or path.suffix in {".db", ".wal", ".shm"})
    )


def test_forget_prospect_scrubs_memory_audit_artifacts_and_graph_threads(
    make_harness, make_event, seed_prospect, tmp_path
):
    harness = make_harness()
    service = harness.service
    marker = "UNIQUE_FORGET_MARKER_9F3A"
    seed_prospect(
        service,
        company=marker,
        contacts=[
            {
                "contact_id": "synthetic-contact",
                "name": marker,
                "role": "Lead",
                "email": f"{marker.lower()}@market.example",
                "consent": "unknown",
            }
        ],
    )
    queued = service.ingest_event(
        make_event(
            "forget-new",
            "new_prospect",
            event_id="evt-forget-new",
            metadata={"product_id": "forge", "company": marker},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    work_id = queued["work_item_id"]
    service.run_until_idle()
    service.remember_fact(
        scope="prospect",
        scope_id="synthetic-team",
        key="fact:secret",
        value=marker,
        source="test",
    )
    service.remember_fact(
        scope="contact",
        scope_id="synthetic-contact",
        key="fact:secret",
        value=marker,
        source="test",
    )
    export = harness.settings.artifact_dir / "weekly-export.txt"
    export.write_text(f"export contains {marker} payload", encoding="utf-8")
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] >= 1
    flow_ids = {
        json.loads(row["data"]).get("flow_trace_id")
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='ingress'")
    }
    flow_ids.discard(None)

    # Capture the graph checkpoint marker before forgetting and verify the store is non-empty.
    assert service.agent_runtime.checkpoint_count() > 0
    checkpoint_path = service.agent_runtime.checkpoint_path
    assert marker.encode() in checkpoint_path.read_bytes()

    deleted_calls = []

    class FakeTraceApi:
        def delete_multiple(self, *, trace_ids):
            deleted_calls.extend(trace_ids)
            return SimpleNamespace(success=True)

    service.telemetry.enabled = True
    service.telemetry._client = SimpleNamespace(api=SimpleNamespace(trace=FakeTraceApi()))

    result = _forget(service, scope="prospect", scope_id="synthetic-team", command_id="forget-prospect-1")

    assert result["tombstone_id"].startswith("tomb-")
    assert result["entries_forgotten"] >= 2
    assert result["graph_threads_scrubbed"] >= 1
    assert result["graph_checkpoint_rows_removed"] > 0
    assert result["files_scrubbed"] >= 1
    assert result["telemetry_traces_redacted"] >= 1
    assert set(deleted_calls) == flow_ids

    active_memory = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope IN ('prospect','contact') "
        "AND scope_id IN ('synthetic-team','synthetic-contact') AND forgotten=0"
    )
    assert active_memory == []
    tombstones = harness.db.fetch_all(
        "SELECT * FROM memory_entries WHERE scope IN ('prospect','contact') "
        "AND scope_id IN ('synthetic-team','synthetic-contact')"
    )
    assert tombstones and all(row["forgotten"] == 1 and row["tombstone"] == 1 for row in tombstones)
    assert all(row["value"] == "" for row in tombstones)
    assert service.agent_runtime.checkpoint_count() == 0
    assert "[forgotten]" in export.read_text(encoding="utf-8")
    assert marker not in export.read_text(encoding="utf-8")
    assert marker.encode() not in _all_sqlite_bytes(tmp_path)

    # No local audit/message/proposal row retains the marker or active facts.
    for table, column in (
        ("messages", "body"),
        ("work_items", "payload"),
        ("inbox_events", "payload"),
        ("proposals", "payload"),
        ("outbox_actions", "payload"),
        ("outbox_actions", "rendered_payload"),
        ("traces", "data"),
        ("checkpoints", "state"),
    ):
        rows = harness.db.fetch_all(f"SELECT {column} AS value FROM {table}")
        for row in rows:
            assert marker not in str(row["value"] or ""), (table, column)
    command = harness.db.fetch_one("SELECT status FROM owner_commands WHERE command_id='forget-prospect-1'")
    assert command["status"] == "applied"
    memory_traces = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='memory'")
    ]
    assert any(data.get("event") == "retention_scrubbed" for data in memory_traces)

    # A fresh context assembly after forgetting cannot retrieve the old facts.
    raw = service._gather_raw(
        {"work_item_id": work_id, "prospect_id": "synthetic-team", "inbound_event_id": None, "purpose": "reply"},
        {"prospect_id": "synthetic-team", "latest_event": {"event_id": "post-forget", "text": "hello", "metadata": {}}},
        agent_id="prospect_engagement",
        task_kind="engagement.reply",
    )
    assert marker not in json.dumps(raw, sort_keys=True, default=str)


def test_forget_contact_preserves_opt_out_suppression_and_other_contacts(
    make_harness, make_event, seed_prospect, tmp_path
):
    harness = make_harness()
    service = harness.service
    marker_one = "CONTACT_ERASE_MARKER_A1"
    marker_two = "OTHER_CONTACT_KEEP_MARKER_B2"
    seed_prospect(
        service,
        contacts=[
            {
                "contact_id": "synthetic-contact",
                "name": f"{marker_one} Person",
                "role": "Lead",
                "email": f"{marker_one.lower()}@market.example",
                "consent": "unknown",
            },
            {
                "contact_id": "second-contact",
                "name": f"{marker_two} Person",
                "role": "Finance",
                "email": f"{marker_two.lower()}@market.example",
                "consent": "unknown",
            },
        ],
    )
    service.ingest_event(
        make_event("contact-work", "new_prospect", event_id="evt-contact-work"),
        harness.settings.source_token,
    )
    service.run_until_idle()
    optout = service.ingest_event(
        make_event(
            "contact-optout",
            "opt_out",
            event_id="evt-contact-optout",
            contact_id="synthetic-contact",
            text="Stop contacting me",
        ),
        harness.settings.source_token,
    )
    assert optout["status"] == "accepted"
    service.remember_fact(
        scope="contact",
        scope_id="synthetic-contact",
        key="fact:note",
        value=f"{marker_one} private contact note",
        source="test",
    )
    assert service.agent_runtime.checkpoint_count() > 0

    result = _forget(service, scope="contact", scope_id="synthetic-contact", command_id="forget-contact-1")

    assert result["suppression_preserved"] is True
    assert result["suppression_count"] == 1
    contact = harness.db.fetch_one("SELECT * FROM contacts WHERE contact_id='synthetic-contact'")
    assert contact["name"] == "[forgotten]"
    assert contact["email"] is None
    assert contact["profile"] == "{}"
    assert contact["consent"] == "opted_out"
    suppression = harness.db.fetch_one(
        "SELECT * FROM contact_suppressions WHERE contact_id='synthetic-contact' AND active=1"
    )
    assert suppression is not None
    other = harness.db.fetch_one("SELECT * FROM contacts WHERE contact_id='second-contact'")
    assert other["name"] == f"{marker_two} Person"
    assert other["email"] == f"{marker_two.lower()}@market.example"
    assert service.agent_runtime.checkpoint_count() == 0
    assert marker_one.encode() not in _all_sqlite_bytes(tmp_path)
    assert marker_two.encode() in _all_sqlite_bytes(tmp_path)


def test_forget_work_scope_only_scrubs_that_work_and_its_threads(
    make_harness, make_event, seed_prospect, tmp_path
):
    harness = make_harness()
    service = harness.service
    marker_a = "WORK_FORGET_MARKER_AA11"
    marker_b = "OTHER_WORK_KEEP_MARKER_BB22"
    seed_prospect(
        service,
        prospect_id="team-a",
        contact_id="contact-a",
        company=f"{marker_a} Company",
        contacts=[
            {
                "contact_id": "contact-a",
                "name": f"{marker_a} Contact",
                "role": "Lead",
                "email": "contact-a@market.example",
                "consent": "unknown",
            }
        ],
    )
    seed_prospect(
        service,
        prospect_id="team-b",
        contact_id="contact-b",
        company=f"{marker_b} Company",
        contacts=[
            {
                "contact_id": "contact-b",
                "name": f"{marker_b} Contact",
                "role": "Lead",
                "email": "contact-b@market.example",
                "consent": "unknown",
            }
        ],
    )
    work_a = service.ingest_event(
        make_event("work-a", "new_prospect", event_id="evt-work-a", prospect_id="team-a", contact_id="contact-a"),
        harness.settings.source_token,
    )
    work_b = service.ingest_event(
        make_event("work-b", "new_prospect", event_id="evt-work-b", prospect_id="team-b", contact_id="contact-b"),
        harness.settings.source_token,
    )
    assert work_a["status"] == "accepted" and work_b["status"] == "accepted"
    service.run_until_idle()
    work_marker_a = "WORK_SCRATCH_ERASE_MARKER_AA11"
    work_marker_b = "WORK_SCRATCH_KEEP_MARKER_BB22"
    service.remember_fact(
        scope="work",
        scope_id=work_a["work_item_id"],
        key="fact:temp",
        value=work_marker_a,
        source="test",
    )
    service.remember_fact(
        scope="work",
        scope_id=work_b["work_item_id"],
        key="fact:keep",
        value=work_marker_b,
        source="test",
    )
    threads_before = service.agent_runtime.checkpoint_count()
    assert threads_before > 0

    result = _forget(
        service,
        scope="work",
        scope_id=work_a["work_item_id"],
        command_id="forget-work-a",
    )
    assert result["graph_checkpoint_rows_removed"] > 0

    thread_a = f"work:{work_a['work_item_id']}"
    assert service.agent_runtime.checkpoint_count(thread_a) == 0
    assert service.agent_runtime.checkpoint_count(f"{thread_a}:research") == 0
    b_work = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_b["work_item_id"],))
    assert b_work["status"] == "done"
    assert service.agent_runtime.checkpoint_count(f"work:{work_b['work_item_id']}") > 0
    contact_a = harness.db.fetch_one("SELECT * FROM contacts WHERE contact_id='contact-a'")
    contact_b = harness.db.fetch_one("SELECT * FROM contacts WHERE contact_id='contact-b'")
    assert contact_a["name"] == f"{marker_a} Contact"
    assert contact_b["name"] == f"{marker_b} Contact"
    assert work_marker_a.encode() not in _all_sqlite_bytes(tmp_path)
    assert work_marker_b.encode() in _all_sqlite_bytes(tmp_path)
