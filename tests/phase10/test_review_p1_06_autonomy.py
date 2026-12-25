"""P1-06: the simulated week includes restart, stop and forget; AUTONOMY cites trace IDs."""
from __future__ import annotations

import json
import re

from operator_agent.persistence.db import Database
from operator_agent.release_docs import generate_release_docs
from operator_agent.simulation import run_four_week_simulation

TRACE_ID_RE = re.compile(r"`(tr-[0-9a-f]+)`")


def test_simulated_week_includes_restart_stop_forget_and_autonomy_cites_traces(tmp_path):
    root = tmp_path / "evidence"
    db_path = tmp_path / "phase5" / "operator.sqlite"
    result = run_four_week_simulation(
        output_root=root,
        database_path=db_path,
        artifact_dir=tmp_path / "artifacts",
        baseline_forecast=6.0,
        reset=True,
    )
    assert result["status"] == "completed"

    # Restart, stop/resume and forget all happened inside the simulated week.
    restart = result["restart"]
    assert restart and restart["day"] == 10
    assert restart["trace_id"].startswith("tr-")
    stop_resume = result["stop_resume"]
    assert stop_resume["stop_result"]["stopped"] is True
    assert stop_resume["stopped_tick"]["stopped"] is True
    assert "stopped" in stop_resume["stopped_run"]["statuses"]
    assert "stopped" in stop_resume["stopped_run"]["statuses"]
    assert stop_resume["resume_result"]["stopped"] is False
    forget = result["forget"]
    assert forget["scrub_status"] == "complete"
    assert forget["tombstone_id"].startswith("tomb-")

    traces = [
        json.loads(line)
        for line in (root / "traces" / "traces.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    trace_by_id = {row["trace_id"]: row for row in traces}
    events = [
        (row["trace_id"], (row.get("data") or {}).get("event") or (row.get("data") or {}).get("result"))
        for row in traces
        if row.get("kind") in {"control", "memory"}
    ]
    event_names = {event for _, event in events}
    assert {
        "service_restarted",
        "stop",
        "resume",
        "heartbeat_skipped_stopped",
        "run_blocked_stopped",
        "subject_forgotten",
        "retention_scrubbed",
    } <= event_names
    assert restart["trace_id"] in trace_by_id

    # Exactly once after the restart: no action has more than one receipt and
    # no outbound message shares a receipt with another message.
    db = Database(db_path)
    try:
        duplicate_receipts = db.fetch_all(
            "SELECT action_id, COUNT(*) AS c FROM receipts WHERE action_id IS NOT NULL "
            "GROUP BY action_id HAVING c > 1"
        )
        assert duplicate_receipts == []
        duplicate_orders = db.fetch_all(
            "SELECT order_id, COUNT(*) AS c FROM delivery_orders GROUP BY order_id HAVING c > 1"
        )
        assert duplicate_orders == []
        duplicate_messages = db.fetch_all(
            "SELECT receipt_id, COUNT(*) AS c FROM messages WHERE direction='outbound' "
            "AND receipt_id IS NOT NULL GROUP BY receipt_id HAVING c > 1"
        )
        assert duplicate_messages == []
    finally:
        db.close()

    docs = generate_release_docs(root, database_path=db_path, output_dir=root)
    autonomy = docs["AUTONOMY.md"].read_text(encoding="utf-8")
    assert "## What it never does" in autonomy
    cited_ids: set[str] = set()
    bullet_lines = [
        line
        for line in autonomy.splitlines()
        if line.startswith("- **")
    ]
    assert bullet_lines
    for line in bullet_lines:
        ids = TRACE_ID_RE.findall(line)
        assert ids, line
        cited_ids.update(ids)
    assert restart["trace_id"] in cited_ids
    # Every cited trace ID exists in the exported traces.
    missing = sorted(identifier for identifier in cited_ids if identifier not in trace_by_id)
    assert missing == []
    for expected in (
        "service_restarted",
        "heartbeat_skipped_stopped",
        "run_blocked_stopped",
        "subject_forgotten",
        "retention_scrubbed",
    ):
        matching = [tid for tid, event in events if event == expected]
        assert matching
        assert any(tid in autonomy for tid in matching), expected
