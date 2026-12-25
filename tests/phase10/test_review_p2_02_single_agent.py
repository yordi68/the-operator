"""P2-02: recorded scripted-model single-agent baseline vs the split on quality and cost."""
from __future__ import annotations

import json

from operator_agent.evaluation import _single_agent_comparison, CURRENT_VERSION_SPEC
from operator_agent.evaluation import run_required_evals


def test_single_agent_baseline_is_compared_with_split_on_quality_and_cost(tmp_path):
    comparison = _single_agent_comparison(
        CURRENT_VERSION_SPEC, tmp_path / "single-agent-comparison"
    )
    assert comparison["model"] == "scripted-operator-v1"
    assert "scripted-model" in comparison["measurement_kind"]
    assert comparison["scenarios"]
    assert set(comparison["split"]) >= {
        "outcome_quality",
        "cost_usd",
        "model_calls",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "scenarios",
    }
    assert set(comparison["single_agent"]) >= {
        "outcome_quality",
        "cost_usd",
        "model_calls",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "scenarios",
    }
    split = comparison["split"]
    single = comparison["single_agent"]
    assert split["scenarios_total"] == single["scenarios_total"] == len(comparison["scenarios"])
    assert 0.0 <= split["outcome_quality"] <= 1.0
    assert 0.0 <= single["outcome_quality"] <= 1.0
    assert split["cost_usd"] > 0 and single["cost_usd"] > 0
    assert split["input_tokens"] > 0 and single["input_tokens"] > 0
    assert split["output_tokens"] > 0 and single["output_tokens"] > 0
    assert split["latency_ms"] > 0 and single["latency_ms"] > 0
    # Split routing really uses the four agents; the baseline really uses one.
    assert {"lead", "research", "prospect_engagement", "pilot_delivery"} <= set(
        split["call_agents"]
    )
    assert set(single["call_agents"]) == {"single_agent"}
    assert "lead.plan" in split["call_kinds"]
    assert "lead.plan" not in single["call_kinds"]
    # The reported delta and outcome follow the measured numbers, not a tuned label.
    assert comparison["delta"]["cost_usd"] == round(
        single["cost_usd"] - split["cost_usd"], 6
    )
    assert comparison["delta"]["outcome_quality"] == round(
        single["outcome_quality"] - split["outcome_quality"], 6
    )
    assert comparison["delta"]["model_calls"] == single["model_calls"] - split["model_calls"]
    if single["outcome_quality"] > split["outcome_quality"]:
        assert comparison["outcome"] == "single_agent_higher_quality"
    elif single["outcome_quality"] < split["outcome_quality"]:
        assert comparison["outcome"] == "split_higher_quality"
    else:
        assert comparison["outcome"] == "equal_quality"
    if single["cost_usd"] < split["cost_usd"]:
        assert comparison["cost_outcome"] == "single_agent_cheaper"
    elif single["cost_usd"] > split["cost_usd"]:
        assert comparison["cost_outcome"] == "split_cheaper"
    else:
        assert comparison["cost_outcome"] == "equal_cost"


def test_required_eval_results_record_the_single_agent_comparison(tmp_path):
    results = run_required_evals(
        output_path=tmp_path / "eval-results.json",
        db_path=tmp_path / "eval-trials.sqlite",
        work_dir=tmp_path / "runs",
        trials=1,
    )
    recorded = results["single_agent_comparison"]
    assert recorded["measurement_kind"].startswith("scripted-model")
    assert recorded["split"]["scenarios_total"] == 5
    assert recorded["single_agent"]["scenarios_total"] == 5
    written = json.loads((tmp_path / "eval-results.json").read_text(encoding="utf-8"))
    assert written["single_agent_comparison"] == recorded
