"""P1-08: memory snapshots show prospect, work and business scopes with replacement/forgetting."""
from __future__ import annotations

import json

from operator_agent.contracts import parse_owner_command
from operator_agent.evidence import snapshot_memory
from operator_agent.simulation import run_four_week_simulation


def test_memory_snapshot_includes_all_scopes_replaced_and_forgotten_entries(
    make_harness, seed_prospect, tmp_path
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    service.remember_fact(
        scope="prospect",
        scope_id="synthetic-team",
        key="fact:note",
        value="OLD_MEMORY_VALUE",
        source="test",
    )
    service.remember_fact(
        scope="prospect",
        scope_id="synthetic-team",
        key="fact:note",
        value="NEW_MEMORY_VALUE",
        source="test",
    )
    service.remember_fact(
        scope="work",
        scope_id="work-1",
        key="fact:work",
        value="work memory value",
        source="test",
    )
    service.remember_fact(
        scope="business",
        scope_id="owner",
        key="fact:biz",
        value="business memory value",
        source="test",
    )
    service.remember_fact(
        scope="contact",
        scope_id="synthetic-contact",
        key="fact:contact",
        value="contact memory value",
        source="test",
    )
    forget = parse_owner_command(
        {
            "command_id": "p1-08-forget-contact",
            "type": "forget_subject",
            "issued_at": service._now().isoformat(),
            "scope": "contact",
            "scope_id": "synthetic-contact",
            "reason": "verified_forget_request",
        }
    )
    result = service.submit_owner_command(forget, service.settings.owner_token)
    assert result["scrub_status"] == "complete"

    path = snapshot_memory(harness.db, 4, tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert {"prospect", "work", "business"} <= set(payload["scopes"])
    assert payload["replaced_entry_count"] >= 1
    assert payload["forgotten_entry_count"] >= 1
    assert payload["active_entry_count"] == payload["entry_count"]
    by_status = {}
    for entry in payload["entries"]:
        by_status.setdefault(entry["status"], []).append(entry)
    assert {"active", "replaced", "forgotten"} <= set(by_status)
    assert any(entry.get("superseded_by") for entry in by_status["replaced"])
    assert all(entry["value"] == "" for entry in by_status["forgotten"])


def test_simulation_memory_snapshots_show_all_scopes_replaced_and_forgotten(tmp_path):
    root = tmp_path / "evidence"
    result = run_four_week_simulation(
        output_root=root,
        database_path=tmp_path / "phase5" / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        baseline_forecast=6.0,
        reset=True,
    )
    assert result["status"] == "completed"
    snapshot = json.loads(
        (root / "memory" / "week-04.json").read_text(encoding="utf-8")
    )
    assert {"prospect", "work", "business"} <= set(snapshot["scopes"])
    assert snapshot["replaced_entry_count"] >= 1
    assert snapshot["forgotten_entry_count"] >= 1
    statuses = {entry["status"] for entry in snapshot["entries"]}
    assert {"active", "replaced", "forgotten"} <= statuses
