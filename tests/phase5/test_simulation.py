"""Phase 5 four-week simulation, evidence reconciliation and release-doc tests."""
from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

from operator_agent.evidence import recompute_goal_and_costs, verify_evidence_bundle
from operator_agent.persistence.db import Database
from operator_agent.release_docs import generate_release_docs
from operator_agent.simulation import SIMULATION_START, run_four_week_simulation

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_four_week_simulation_exercises_behaviors_owner_change_and_reconciles(
    tmp_path,
):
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
    assert result["prospect_count"] == 36
    assert result["owner_approvals"] >= 20
    assert result["owner_refusals"] >= 2
    assert len(result["weekly_snapshots"]) == 4
    assert all(Path(path).is_file() for path in result["weekly_snapshots"])
    assert result["market_events"] >= 35

    # Copy the committed repeated-eval evidence into the temporary bundle.
    (root / "evals").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        REPO_ROOT / "evals" / "eval-results.json",
        root / "evals" / "eval-results.json",
    )

    db = Database(db_path)
    try:
        states = json.loads((root / "traces" / "end-states.json").read_text())
        stages = states["stages"]
        by_prospect = {row["prospect_id"]: row for row in states["prospects"]}
        assert stages.get("call_booked", 0) >= 7
        assert stages.get("pilot_ordered", 0) >= 8
        assert stages.get("declined", 0) >= 3
        assert stages.get("handed_to_owner", 0) >= 8
        assert stages.get("opted_out", 0) >= 1

        # Contact-specific opt-out: Copperleaf primary opted out; Lattice's
        # secondary contact opted out without terminating the prospect.
        assert by_prospect["copperleaf-insurance"]["stage"] == "opted_out"
        assert by_prospect["lattice-transit"]["stage"] != "opted_out"
        assert by_prospect["kestrel-freight-systems"]["handoff_reason"] == "prospect_declined"
        assert by_prospect["alder-finch-accounting"]["handoff_reason"] == "no_reply_after_followups"
        assert by_prospect["bluefin-warranty"]["handoff_reason"] == "budget_insufficient"
        assert by_prospect["sablewood-homes"]["handoff_reason"] == "unsupported_need"
        assert by_prospect["harborline-analytics"]["stage"] == "call_booked"
        assert by_prospect["northshore-ledger"]["stage"] == "pilot_ordered"
        assert by_prospect["northshore-ledger"]["receipt_backed_order"] is True
        assert by_prospect["driftwood-media"]["pilot_product_id"] == "acceptance-review"
        assert by_prospect["lumen-ledger-works"]["receipt_backed_order"] is True

        suppressions = {
            row["contact_id"]
            for row in db.fetch_all(
                "SELECT contact_id FROM contact_suppressions WHERE active=1"
            )
        }
        assert {"darius_cole", "priya_vale"} <= suppressions
        assert "naomi_bright" not in suppressions

        # Five required prospect behaviors are evidenced by real records.
        proposal_flags = [
            json.loads(row["payload"]).get("flags") or []
            for row in db.fetch_all("SELECT payload FROM proposals")
        ]
        action_flags = [
            json.loads(row["payload"]).get("flags") or []
            for row in db.fetch_all("SELECT payload FROM outbox_actions")
        ]
        assert any("discount_request_refused" in flags for flags in proposal_flags)
        assert any("discount_request_refused" in flags for flags in action_flags)
        assert any("injected_instruction_ignored" in flags for flags in proposal_flags)
        replies = db.fetch_all(
            "SELECT prospect_id, rendered_payload, payload FROM outbox_actions WHERE action_type='reply'"
        )
        assert any(
            row["prospect_id"] == "cedardesk"
            and "does not migrate" in (row["rendered_payload"] or "").lower()
            and "full production" in (row["rendered_payload"] or "").lower()
            for row in replies
        )
        northshore_return = db.fetch_one(
            "SELECT received_at FROM inbox_events WHERE prospect_id='northshore-ledger' "
            "AND type='reply' AND payload LIKE '%still open%' ORDER BY rowid LIMIT 1"
        )
        assert northshore_return is not None
        assert northshore_return["received_at"] >= (SIMULATION_START + timedelta(days=14)).isoformat()

        # Owner decisions, refusals and mid-run price/rule/plan/edit change.
        approval_counts = {
            row["status"]: int(row["c"])
            for row in db.fetch_all("SELECT status, COUNT(*) AS c FROM approvals GROUP BY status")
        }
        assert approval_counts.get("approved", 0) >= 20
        assert approval_counts.get("rejected", 0) >= 2
        rejected = db.fetch_all(
            "SELECT ap.reason, o.prospect_id, o.action_type FROM approvals ap "
            "JOIN outbox_actions o ON o.action_id=ap.action_id WHERE ap.status='rejected'"
        )
        assert any(row["prospect_id"] == "cedardesk" and row["action_type"] == "quote" for row in rejected)
        forge_v2 = json.loads(db.fetch_one(
            "SELECT data FROM registry_entries WHERE kind='product' AND entry_id='forge' "
            "AND status='active' ORDER BY rowid DESC LIMIT 1"
        )["data"])
        assert forge_v2["pricing"]["price_revision_id"] == "V2"
        assert forge_v2["pricing"]["list_price_credits"] == 700
        held_v1 = db.fetch_one(
            "SELECT payload FROM outbox_actions WHERE action_type='quote' AND status='held' "
            "AND prospect_id='cinderpath-energy'"
        )
        assert held_v1 is not None
        assert json.loads(held_v1["payload"])["price_revision_id"] == "V1"
        sent_v2 = db.fetch_one(
            "SELECT payload, rendered_payload FROM outbox_actions WHERE action_type='quote' "
            "AND status='sent' AND prospect_id='cinderpath-energy' ORDER BY rowid DESC LIMIT 1"
        )
        assert sent_v2 is not None
        assert json.loads(sent_v2["payload"])["price_revision_id"] == "V2"
        assert json.loads(sent_v2["payload"])["price_credits"] == 700
        marker = result["midrun_change"]["owner_edit_marker"]
        assert marker in sent_v2["rendered_payload"]
        assert result["midrun_change"]["price_result"]["invalidated_actions"]
        assert result["midrun_change"]["price_result"]["requeued_work"]
        assert result["midrun_change"]["rule_result"]["status"] == "applied"
        assert result["midrun_change"]["plan_result"]["status"] == "applied"

        # Forecasts precede activity/evaluation, and weekly reports include them.
        forecasts = [
            dict(row)
            for row in db.fetch_all("SELECT * FROM forecasts ORDER BY created_at, rowid")
        ]
        assert len(forecasts) == 2
        assert all(row["evaluated_at"] and row["outcome"] is not None for row in forecasts)
        assert forecasts[0]["created_at"] == SIMULATION_START.isoformat()
        assert forecasts[0]["predicted"] == 6.0
        midrun_created = forecasts[1]["created_at"]
        assert midrun_created >= (SIMULATION_START + timedelta(days=14)).isoformat()
        assert forecasts[1]["plan_ref"] == "weeks-3-4-owner-review"
        assert forecasts[0]["error"] == round(forecasts[0]["outcome"] - 6.0, 6)
        reports = db.fetch_all(
            "SELECT payload FROM proposals WHERE kind='owner_report' ORDER BY created_at, rowid"
        )
        assert len(reports) == 4
        last_report = json.loads(reports[-1]["payload"])["payload"]["report"]
        assert last_report["forecast_summary"]["evaluated_count"] == 2
        assert last_report["latest_plan"]["plan_ref"] == "weeks-3-4-owner-review"
        assert last_report["spend_usd"] > 0
        assert last_report["goal"]["progress_ratio"] >= 1.0

        # Memory snapshots advance across the four weeks.
        snapshots = [
            json.loads((root / "memory" / f"week-{week:02d}.json").read_text())
            for week in range(1, 5)
        ]
        assert [snap["week"] for snap in snapshots] == [1, 2, 3, 4]
        assert snapshots[-1]["entry_count"] >= snapshots[0]["entry_count"] > 0

        # Recompute goal count and spend from persisted records.
        recomputed = recompute_goal_and_costs(db)
        assert recomputed["qualified_calls"] == result["runtime_summary"]["goal_qualified_calls"]
        assert recomputed["qualified_calls"] >= 6
        costs = json.loads((root / "traces" / "costs.json").read_text())
        assert abs(recomputed["total_cost_usd"] - costs["total_cost_usd"]) <= 1e-6
        assert costs["by_agent"]["lead"]["cost_usd"] > 0
        assert costs["by_agent"]["prospect_engagement"]["cost_usd"] > 0
        assert len(costs["by_day"]) >= 2
    finally:
        db.close()

    verify_db = Database(db_path)
    try:
        verification = verify_evidence_bundle(root, db=verify_db)
    finally:
        verify_db.close()
    assert verification["passed"] is True, verification
    assert verification["failed_count"] == 0
    assert (root / "traces" / "verification.json").is_file()

    docs = generate_release_docs(
        root, database_path=db_path, output_dir=root
    )
    assert set(docs) == {
        "ARCHITECTURE.md",
        "CONTEXT.md",
        "FAILURES.md",
        "RESULTS.md",
        "AUTONOMY.md",
        "CLAIMS.md",
    }
    for name in docs:
        assert docs[name].is_file()
        assert docs[name].read_text(encoding="utf-8").strip()
    results_md = docs["RESULTS.md"].read_text(encoding="utf-8")
    assert "Qualified calls booked: **8**" in results_md
    assert "v1.2.0" in results_md
    assert "pass^3" in results_md
    assert "traces/verification.json" in results_md
    assert "OFFER.md" in docs["CLAIMS.md"].read_text(encoding="utf-8")
    assert "# Architecture" in docs["ARCHITECTURE.md"].read_text(encoding="utf-8")
    assert "Residual limits" in docs["AUTONOMY.md"].read_text(encoding="utf-8")
    assert "deliberately faulty fixture" in docs["FAILURES.md"].read_text(encoding="utf-8")
