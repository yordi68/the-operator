"""Review P1-05/P1-10 release-document content checks."""
from __future__ import annotations

import json
import re
from pathlib import Path

from operator_agent.core.clock import DeterministicClock
from operator_agent.persistence.db import Database
from operator_agent.registries.defaults import PRODUCTS_DEFAULT
from operator_agent.registries.store import RegistryStore
from operator_agent.release_docs import generate_release_docs

REPO_ROOT = Path(__file__).resolve().parents[2]


def _generate(tmp_path: Path) -> dict[str, Path]:
    db_path = tmp_path / "operator.sqlite"
    db = Database(db_path)
    db.migrate()
    RegistryStore(db, DeterministicClock()).seed_defaults()
    db.close()
    return generate_release_docs(REPO_ROOT, database_path=db_path, output_dir=tmp_path / "out")


def _traces() -> list[dict]:
    path = REPO_ROOT / "traces" / "traces.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_results_reports_messages_claims_optouts_pilots_restarts_and_scripted_prices(tmp_path):
    docs = _generate(tmp_path)
    results = docs["RESULTS.md"].read_text(encoding="utf-8")
    claims = json.loads((REPO_ROOT / "traces" / "claims.json").read_text())["messages"]
    end_states = json.loads((REPO_ROOT / "traces" / "end-states.json").read_text())
    approvals = json.loads((REPO_ROOT / "traces" / "approvals.json").read_text())["approvals"]

    # Messages sent, approved and refused.
    assert f"Outbound messages sent: **{len(claims)}**" in results
    assert "Messages by type:" in results
    approved = sum(1 for row in approvals if row.get("status") == "approved")
    rejected = sum(1 for row in approvals if row.get("status") == "rejected")
    assert f'"approved": {approved}' in results
    assert f'"rejected": {rejected}' in results

    # Claims with their evidence files.
    assert "| Product | Claim | Evidence file |" in results
    for product in PRODUCTS_DEFAULT:
        for claim in product["claims"]:
            assert f"`{claim['claim_id']}`" in results
            assert f"`{claim['evidence_file']}`" in results

    # Opt-outs honored.
    optout_events = [
        row
        for row in _traces()
        if row.get("kind") == "ingress"
        and (row.get("data") or {}).get("result") == "explicit_opt_out_committed"
    ]
    assert f"Explicit opt-out events recorded: **{len(optout_events)}**" in results
    assert re.search(
        r"Outbound messages to opted-out contacts after their opt-out: \*\*\d+\*\*", results
    )

    # Pilots ordered and their states.
    pilots = [
        row
        for row in end_states["prospects"]
        if row.get("pilot_status") or row.get("order_status") or row.get("order_id")
    ]
    assert f"Pilots ordered: **{len(pilots)}**" in results
    for row in pilots:
        assert f"`{row['prospect_id']}`" in results
        assert f"`{row['order_id']}`" in results

    # Repeated actions after restarts (reported from traces, or stated as not recorded).
    assert "## Repeated actions after restarts" in results
    assert "Restart events recorded" in results
    assert "Duplicate committed operation IDs in the sales week:" in results

    # Scripted-model prices are disclosed as invented.
    assert "Model prices are invented for the scripted model" in results
    assert "INPUT_USD_PER_1K" in results
    assert "OUTPUT_USD_PER_1K" in results


def test_architecture_and_context_are_generated_from_current_code_and_evidence(tmp_path):
    docs = _generate(tmp_path)
    architecture = docs["ARCHITECTURE.md"].read_text(encoding="utf-8")
    context = docs["CONTEXT.md"].read_text(encoding="utf-8")

    # Architecture: two pages at most, one-versus-several reasons and measured effects.
    assert len(architecture.split()) <= 1100
    assert "## Agents and one-versus-several choices" in architecture
    assert "Measured effect:" in architecture
    assert "Measured effect: Measured" not in architecture
    evals = json.loads((REPO_ROOT / "evals" / "eval-results.json").read_text())
    current = evals["faulty_fixture_disclosure"]["current_version"]
    comparison = evals["comparison_metrics"]["by_version"][current]
    assert f"${comparison['direct']['cost_usd']}" in architecture
    assert f"${comparison['lead']['cost_usd']}" in architecture
    assert "No single-agent A/B baseline was run" in architecture
    assert "## How a product, rule or agent is added" in architecture
    assert "PRODUCTS_DEFAULT" in architecture
    assert "UpdateRuleCommand" in architecture
    assert "AGENTS_DEFAULT" in architecture
    assert "leases" in architecture
    assert "backoff" in architecture
    assert "/local/*" in architecture
    assert "owner approval" in architecture
    for budget in ("8000", "5200", "6000", "5000", "4000"):
        assert budget in architecture

    # Context: per-agent sources, sizes, write-back, exclusions, shared facts,
    # replacement/forgetting and commitments through compaction.
    assert "Kept out" in context
    assert "Measured context sizes" in context
    assert "Shared facts and their single source" in context
    assert "Replacement and forgetting" in context
    assert "Commitments through compaction" in context
    assert "superseded_by" in context
    assert "forgotten=1" in context
    assert "open_commitments" in context
    assert "P2-04" in context
    assert "context_assembled" in context
    for budget in ("8000", "5200", "6000", "5000", "4000"):
        assert budget in context
