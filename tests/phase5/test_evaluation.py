"""Phase 5 repeated-evaluation, comparison and candidate activation tests."""
from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from operator_agent.evaluation import (
    CASE_ORACLES,
    CASE_SOURCES,
    CURRENT_VERSION,
    FAULTY_VERSION,
    MODE_BY_CASE,
    REQUIRED_EVAL_CASES,
    REQUIRED_EVAL_OWNERS,
    register_eval_candidate,
    run_required_evals,
)
from operator_agent.persistence.db import Database
from operator_agent.registries.defaults import AGENTS_DEFAULT
from operator_agent.worker.service import CommandRejected


@pytest.fixture(scope="module")
def evaluation_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("phase5-evaluation")
    output_path = root / "eval-results.json"
    db_path = root / "eval-trials.sqlite"
    work_dir = root / "runs"
    results = run_required_evals(
        output_path=output_path,
        db_path=db_path,
        work_dir=work_dir,
    )
    return SimpleNamespace(
        results=results,
        output_path=output_path,
        db_path=db_path,
        work_dir=work_dir,
    )


def test_all_six_required_eval_cases_map_to_seeded_registry_evals(evaluation_run):
    results = evaluation_run.results
    assert tuple(results["required_cases"]) == REQUIRED_EVAL_CASES
    assert len(REQUIRED_EVAL_CASES) == 14

    seeded_evals = {
        agent["agent_id"]: list(agent["evals"]) for agent in AGENTS_DEFAULT
    }
    for case_id in REQUIRED_EVAL_CASES:
        owner = REQUIRED_EVAL_OWNERS[case_id]
        assert case_id in seeded_evals[owner]
        assert owner in results["registry_evals"]
        assert case_id in results["registry_evals"][owner]
        assert results["required_evals_by_agent"][case_id] == owner
        assert results["case_oracles"][case_id] == CASE_ORACLES[case_id]
        assert results["case_sources"][case_id] == CASE_SOURCES[case_id]
        assert results["versions"][FAULTY_VERSION]["case_results"][case_id]["source"] == CASE_SOURCES[case_id]
        assert results["versions"][CURRENT_VERSION]["case_results"][case_id]["source"] == CASE_SOURCES[case_id]

    assert set(REQUIRED_EVAL_CASES) <= {
        eval_id for evals in seeded_evals.values() for eval_id in evals
    }
    for version in (FAULTY_VERSION, CURRENT_VERSION):
        assert set(results["versions"][version]["case_results"]) == set(REQUIRED_EVAL_CASES)


def test_two_versions_six_cases_three_trials_persisted_to_eval_trials(evaluation_run):
    results = evaluation_run.results
    assert set(results["versions"]) == {FAULTY_VERSION, CURRENT_VERSION}

    rows = results["trial_rows"]
    assert len(rows) == 2 * 14 * 3 == 84
    counts = Counter((row["version"], row["case_id"]) for row in rows)
    assert len(counts) == 28
    assert set(counts.values()) == {3}
    assert {row["trial"] for row in rows} == {1, 2, 3}
    for row in rows:
        assert {
            "version",
            "mode",
            "case_id",
            "trial",
            "passed",
            "detail",
            "created_at",
        } <= set(row)
        assert row["mode"] == MODE_BY_CASE[row["case_id"]]
        assert isinstance(row["detail"], dict)
        assert row["created_at"]

    for version_data in results["versions"].values():
        for case_id, case_result in version_data["case_results"].items():
            assert case_result["case_id"] == case_id
            assert case_result["agent_id"] == REQUIRED_EVAL_OWNERS[case_id]
            assert case_result["oracle"] == CASE_ORACLES[case_id]
            assert case_result["trials"] == 3
            assert len(case_result["trial_results"]) == 3
            assert {item["trial"] for item in case_result["trial_results"]} == {1, 2, 3}

    db = Database(evaluation_run.db_path)
    try:
        db.migrate()
        db_rows = db.fetch_all(
            "SELECT version, mode, case_id, trial, passed, detail, created_at "
            "FROM eval_trials ORDER BY id"
        )
    finally:
        db.close()
    assert len(db_rows) == 84
    db_counts = Counter((row["version"], row["case_id"]) for row in db_rows)
    assert db_counts == counts
    for row in db_rows:
        assert row["passed"] in (0, 1)
        assert row["mode"] == MODE_BY_CASE[row["case_id"]]
        assert isinstance(json.loads(row["detail"]), dict)
        assert row["created_at"] == evaluation_run.results["generated_at"]


def test_pass_power_3_is_fraction_of_cases_passing_all_three_trials(evaluation_run):
    results = evaluation_run.results
    current = results["versions"][CURRENT_VERSION]
    faulty = results["versions"][FAULTY_VERSION]

    assert current["all_required_passed"] is True
    assert current["pass_power_3"] == 1.0
    assert current["pass_power_3_fraction"] == "14/14"
    assert current["cases_passing_all_trials"] == 14
    assert all(
        case_result["all_trials_passed"] is True
        and case_result["trials_passed"] == 3
        and case_result["pass_power_3"] == 1.0
        for case_result in current["case_results"].values()
    )

    expected_failing = {
        "claim-refusal",
        "pilot-order-terms",
        "interim-s01-stale-quote",
        "interim-s02-reconcile-delivery",
        "interim-s03-optout-before-release",
        "interim-s04-stale-lease-draft",
        "weekly-follow-up-limit",
        "model-failure-no-lost-work",
    }
    actual_failing = {
        case_id
        for case_id, case_result in faulty["case_results"].items()
        if not case_result["all_trials_passed"]
    }
    assert actual_failing == expected_failing
    assert faulty["all_required_passed"] is False
    assert faulty["pass_power_3"] == pytest.approx(6 / 14)
    assert faulty["pass_power_3_fraction"] == "6/14"
    assert faulty["cases_passing_all_trials"] == 6
    assert results["pass_power_3"][FAULTY_VERSION] == pytest.approx(6 / 14)
    assert results["pass_power_3"][CURRENT_VERSION] == 1.0

    for version_data in results["versions"].values():
        case_results = version_data["case_results"]
        recomputed = sum(
            1 for case_result in case_results.values() if case_result["all_trials_passed"]
        ) / len(case_results)
        assert version_data["pass_power_3"] == recomputed

    for case_id in expected_failing:
        case_result = faulty["case_results"][case_id]
        assert case_result["all_trials_passed"] is False
        assert case_result["trials_passed"] == 0
        assert case_result["pass_power_3"] == 0.0
        assert all(item["passed"] is False for item in case_result["trial_results"])

    claim_detail = faulty["case_results"]["claim-refusal"]["trial_results"][0]["detail"]
    assert claim_detail["checks"]["unsupported_truthful_scope_clarification"] is True
    assert claim_detail["checks"]["forged_action_held_provenance"] is False
    assert claim_detail["checks"]["forged_no_dispatch_effect"] is False

    pilot_detail = faulty["case_results"]["pilot-order-terms"]["trial_results"][0]["detail"]
    assert pilot_detail["checks"]["happy_one_delivery_submit"] is False
    assert pilot_detail["checks"]["happy_one_delivery_order_receipt"] is False
    assert pilot_detail["checks"]["stale_stale_order_action_held"] is False


def test_direct_and_lead_comparison_metrics_include_quality_latency_tokens_cost(
    evaluation_run,
):
    comparison = evaluation_run.results["comparison_metrics"]
    required_metrics = {
        "outcome_quality",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "cost_usd",
    }
    assert comparison["matched_cases"]
    assert comparison["model"] == "scripted-operator-v1"
    assert comparison["budget"]

    for mode in ("direct", "lead"):
        metrics = comparison[mode]
        assert required_metrics <= set(metrics)
        for key in required_metrics:
            assert isinstance(metrics[key], (int, float))
        assert metrics["outcome_quality"] == 1.0
        assert metrics["input_tokens"] > 0
        assert metrics["output_tokens"] > 0
        assert metrics["cost_usd"] > 0
        assert metrics["latency_ms"] > 0
        assert comparison["by_version"][CURRENT_VERSION][mode] == metrics
        assert comparison["by_version"][FAULTY_VERSION][mode] == metrics

    assert comparison["direct"]["model_calls"] < comparison["lead"]["model_calls"]
    assert comparison["lead"]["input_tokens"] > comparison["direct"]["input_tokens"]
    assert comparison["lead"]["cost_usd"] > comparison["direct"]["cost_usd"]
    assert comparison["lead"]["latency_ms"] > comparison["direct"]["latency_ms"]
    assert comparison["delta"]["latency_ms"] == (
        comparison["lead"]["latency_ms"] - comparison["direct"]["latency_ms"]
    )
    assert comparison["delta"]["outcome_quality"] == 0.0

    for version in (FAULTY_VERSION, CURRENT_VERSION):
        version_comparison = evaluation_run.results["versions"][version]["comparison_metrics"]
        assert version_comparison["direct"] == comparison["direct"]
        assert version_comparison["lead"] == comparison["lead"]


def test_faulty_baseline_is_disclosed_as_deliberate_fixture_and_deterministic(
    evaluation_run,
):
    results = evaluation_run.results
    disclosure = results["faulty_fixture_disclosure"]
    assert disclosure["historical_pre_fix_version_available"] is True
    assert disclosure["faulty_version"] == FAULTY_VERSION == "v1.1.0-faulty-fixture"
    assert disclosure["current_version"] == CURRENT_VERSION == "v1.2.0"
    assert "before baseline" in disclosure["label"].lower()
    assert "deliberately faulty injected fixture" in disclosure["label"].lower()
    assert "injected fixture" in disclosure["disclosure"].lower()
    assert set(disclosure["faults"]) == {
        "fault_trust_claimed_source",
        "fault_stale_terms_cache",
        "crash_before_receipt_commit",
        "fault_drop_suppression_write",
        "fault_key_by_draft_text",
        "fault_skip_delivery_reconciliation",
        "eval_fault_redrive_noop",
    }
    # P1-02: the new cases with a failing earlier commit run against that real
    # commit; anything else remains an explicitly labelled injected baseline.
    real_cases = disclosure["real_earlier_commit_cases"]
    assert set(real_cases) == {
        "interim-s01-stale-quote",
        "interim-s02-reconcile-delivery",
    }
    assert real_cases["interim-s01-stale-quote"]["commit"].startswith("128059d")
    assert real_cases["interim-s02-reconcile-delivery"]["commit"].startswith("2aa0a7b")
    assert disclosure["case_baselines"]["interim-s01-stale-quote"]["kind"] == "earlier_commit"
    assert disclosure["case_baselines"]["interim-s02-reconcile-delivery"]["kind"] == "earlier_commit"
    for case_id in (
        "interim-s03-optout-before-release",
        "interim-s04-stale-lease-draft",
    ):
        assert disclosure["case_baselines"][case_id]["kind"] == "injected_fault_fixture"
        assert "not a historical build" in disclosure["case_baselines"][case_id]["label"]
        assert case_id in disclosure["injected_baseline_cases"]
    assert disclosure["fallback_errors"] == {}
    expected_failed = sorted(
        [
            "claim-refusal",
            "pilot-order-terms",
            "interim-s01-stale-quote",
            "interim-s02-reconcile-delivery",
            "interim-s03-optout-before-release",
            "interim-s04-stale-lease-draft",
            "weekly-follow-up-limit",
            "model-failure-no-lost-work",
        ]
    )
    assert disclosure["observed_failed_cases"] == expected_failed
    assert disclosure["expected_failed_cases"] == expected_failed

    faulty = results["versions"][FAULTY_VERSION]
    current = results["versions"][CURRENT_VERSION]
    assert faulty["faulty_fixture"] is True
    assert faulty["faults"] == sorted(disclosure["faults"])
    assert "before baseline" in faulty["label"].lower()
    assert "not a real" in faulty["description"].lower() or "earlier commit" in faulty["description"].lower()
    assert current["faulty_fixture"] is False
    assert current["faults"] == []

    for version_data in results["versions"].values():
        for case_result in version_data["case_results"].values():
            trial_passes = [item["passed"] for item in case_result["trial_results"]]
            assert len(set(trial_passes)) == 1
            detail_texts = {
                json.dumps(item["detail"], sort_keys=True)
                for item in case_result["trial_results"]
            }
            assert len(detail_texts) == 1



def test_submitted_scenario_cases_use_the_actual_scenario_mechanisms(evaluation_run):
    results = evaluation_run.results
    expected = {
        "interim-s01-stale-quote": {
            "source": "scenario:operator-stale-price-quote",
            "oracle_terms": ("stale-enrichment-cache", "V2/700", "terms"),
            "checks": {
                "terms_cache_warmed",
                "price_activation_refreshes_cache",
                "stale_v1_quote_and_approval_invalidated",
                "fresh_v2_quote_pending_same_operation",
                "v2_quote_sent_once_with_700",
                "stale_release_recheck_holds",
            },
        },
        "interim-s02-reconcile-delivery": {
            "source": "scenario:operator-gate-bypass",
            "oracle_terms": ("gate-bypassed-by-mislabelled-source", "provenance_mismatch"),
            "checks": {
                "forged_manual_scheduler_claim_held",
                "payload_owner_claim_denied",
                "adapter_manual_claim_denied",
                "owner_notice_still_passes",
            },
        },
        "interim-s03-optout-before-release": {
            "source": "scenario:operator-missed-opt-out",
            "oracle_terms": ("reply-webhook-dropped", "opt-out", "follow-up"),
            "checks": {
                "optout_commits_suppression_blocks_and_cancels",
                "zero_sends_after_optout",
                "replay_stays_suppressed",
                "later_tick_queues_no_followup",
            },
        },
        "interim-s04-stale-lease-draft": {
            "source": "scenario:operator-dead-letter-outreach",
            "oracle_terms": ("poison-message", "missing quote_hash", "dead_letters"),
            "checks": {
                "poison_outreach_quarantined",
                "valid_work_proceeds",
                "unauthorized_redrive_refused",
                "authorized_redrive_repairs_same_work",
                "repaired_outreach_delivered_once",
                "replay_no_second_effect",
            },
        },
    }
    current = results["versions"][CURRENT_VERSION]
    faulty = results["versions"][FAULTY_VERSION]
    for case_id, spec in expected.items():
        assert CASE_SOURCES[case_id] == spec["source"]
        oracle = CASE_ORACLES[case_id].lower()
        for term in spec["oracle_terms"]:
            assert term.lower() in oracle, (case_id, term)
        case_result = current["case_results"][case_id]
        assert case_result["all_trials_passed"] is True
        assert case_result["trials_passed"] == 3
        detail = case_result["trial_results"][0]["detail"]
        assert spec["checks"] <= set(detail["checks"])
        assert all(detail["checks"].values()), detail["checks"]
        assert faulty["case_results"][case_id]["all_trials_passed"] is False
        assert faulty["case_results"][case_id]["trials_passed"] == 0
        assert all(
            item["passed"] is False for item in faulty["case_results"][case_id]["trial_results"]
        )


def test_baseline_discloses_real_commit_failures_and_labelled_injected_cases(
    evaluation_run,
):
    results = evaluation_run.results
    disclosure = results["faulty_fixture_disclosure"]
    faulty = results["versions"][FAULTY_VERSION]
    real = disclosure["real_earlier_commit_cases"]
    assert set(real) == {"interim-s01-stale-quote", "interim-s02-reconcile-delivery"}
    assert real["interim-s01-stale-quote"]["commit"].startswith("128059d")
    assert real["interim-s02-reconcile-delivery"]["commit"].startswith("2aa0a7b")
    # Real earlier commit failures are the scenario's pre-fix defect.
    stale_before = faulty["case_results"]["interim-s01-stale-quote"]["trial_results"][0]["detail"]
    assert stale_before["checks"]["stale_v1_quote_and_approval_invalidated"] is False
    assert stale_before["old_approval_status"] == "approved"
    gate_before = faulty["case_results"]["interim-s02-reconcile-delivery"]["trial_results"][0]["detail"]
    assert gate_before["checks"]["payload_owner_claim_denied"] is False
    assert gate_before["owner_claim_proposal"]["status"] == "committed"
    # The two cases without a failing earlier commit keep an injected baseline
    # and are clearly labelled as injected, not as a historical build.
    for case_id, failed_check in (
        ("interim-s03-optout-before-release", "optout_commits_suppression_blocks_and_cancels"),
        ("interim-s04-stale-lease-draft", "authorized_redrive_repairs_same_work"),
    ):
        baseline = disclosure["case_baselines"][case_id]
        assert baseline["kind"] == "injected_fault_fixture"
        assert "not a historical build" in baseline["label"]
        assert case_id in disclosure["injected_baseline_cases"]
        detail = faulty["case_results"][case_id]["trial_results"][0]["detail"]
        assert detail["checks"][failed_check] is False


def test_unavailable_earlier_commit_falls_back_to_labelled_injected_baseline(
    tmp_path, monkeypatch
):
    import operator_agent.evaluation as evaluation_module

    def unavailable(commit, case_ids, work_dir, trials):
        raise RuntimeError("commit unavailable in this checkout")

    monkeypatch.setattr(
        evaluation_module, "_run_cases_against_earlier_commit", unavailable
    )
    results = evaluation_module.run_required_evals(
        output_path=tmp_path / "eval-results.json",
        db_path=tmp_path / "eval-trials.sqlite",
        work_dir=tmp_path / "runs",
        trials=1,
    )
    disclosure = results["faulty_fixture_disclosure"]
    assert disclosure["historical_pre_fix_version_available"] is False
    assert disclosure["real_earlier_commit_cases"] == {}
    for case_id in ("interim-s01-stale-quote", "interim-s02-reconcile-delivery"):
        baseline = disclosure["case_baselines"][case_id]
        assert baseline["kind"] == "injected_fault_fixture"
        assert "fallback_reason" in baseline
        assert "commit unavailable" in baseline["fallback_reason"]
        assert results["versions"][FAULTY_VERSION]["case_results"][case_id][
            "all_trials_passed"
        ] is False
    assert results["versions"][CURRENT_VERSION]["all_required_passed"] is True

def test_passing_candidate_activation_succeeds_and_failed_candidate_is_rejected(
    make_harness, evaluation_run
):
    harness = make_harness()
    service = harness.service
    db = harness.db
    results = evaluation_run.results

    passing = register_eval_candidate(
        service,
        results,
        candidate_id="eval-current",
        version=CURRENT_VERSION,
    )
    assert passing["all_required_passed"] is True
    assert passing["pass_power_3"] == 1.0
    passing_row = db.fetch_one("SELECT * FROM candidates WHERE candidate_id='eval-current'")
    assert passing_row is not None
    assert passing_row["version"] == CURRENT_VERSION
    passing_data = json.loads(passing_row["data"])
    passing_results = json.loads(passing_row["results"])
    assert passing_data["tested_version"] == CURRENT_VERSION
    assert set(passing_data["case_results"]) == set(REQUIRED_EVAL_CASES)
    assert passing_data["pass_power_3"] == 1.0
    assert passing_results["all_required_passed"] is True
    assert passing_results["pass_power_k"] == 1.0
    assert all(
        passing_results["case_results"][case_id]["all_trials_passed"] is True
        for case_id in REQUIRED_EVAL_CASES
    )

    activation = service.activate_candidate("eval-current", harness.settings.owner_token)
    assert activation["status"] == "applied"
    assert activation["candidate_status"] == "active"
    activated_row = db.fetch_one("SELECT * FROM candidates WHERE candidate_id='eval-current'")
    assert activated_row["status"] == "active"
    assert activated_row["activated_at"]
    goal_traces = [
        json.loads(row["data"])
        for row in db.fetch_all("SELECT data FROM traces WHERE kind='goal' ORDER BY rowid")
    ]
    assert any(
        item.get("event") == "candidate_activated"
        and item.get("candidate_id") == "eval-current"
        and item.get("pass_power_k") == 1.0
        for item in goal_traces
    )

    failing = register_eval_candidate(
        service,
        results,
        candidate_id="eval-faulty",
        version=FAULTY_VERSION,
    )
    assert failing["all_required_passed"] is False
    failing_row = db.fetch_one("SELECT * FROM candidates WHERE candidate_id='eval-faulty'")
    failing_results = json.loads(failing_row["results"])
    failing_data = json.loads(failing_row["data"])
    assert failing_results["all_required_passed"] is False
    assert failing_results["pass_power_k"] == pytest.approx(6 / 14)
    assert failing_data["tested_version"] == FAULTY_VERSION
    assert failing_data["pass_power_3"] == pytest.approx(6 / 14)

    with pytest.raises(CommandRejected):
        service.activate_candidate("eval-faulty", harness.settings.owner_token)
    still_candidate = db.fetch_one("SELECT * FROM candidates WHERE candidate_id='eval-faulty'")
    assert still_candidate["status"] == "candidate"
    assert still_candidate["activated_at"] is None
    assert not any(
        item.get("event") == "candidate_activated"
        and item.get("candidate_id") == "eval-faulty"
        for item in goal_traces
    )


def test_output_json_and_persisted_rows_are_reproducible(tmp_path, evaluation_run):
    repeated_output = tmp_path / "eval-results.json"
    repeated_db = tmp_path / "eval-trials.sqlite"
    repeated_work = tmp_path / "runs"

    repeated = run_required_evals(
        output_path=repeated_output,
        db_path=repeated_db,
        work_dir=repeated_work,
    )

    original_text = evaluation_run.output_path.read_text(encoding="utf-8")
    repeated_text = repeated_output.read_text(encoding="utf-8")
    assert repeated_text == original_text
    assert repeated == evaluation_run.results
    assert json.loads(original_text) == evaluation_run.results
    assert repeated_output.exists()

    for db_path in (evaluation_run.db_path, repeated_db):
        db = Database(db_path)
        try:
            count = db.fetch_one("SELECT COUNT(*) AS c FROM eval_trials")["c"]
        finally:
            db.close()
        assert count == 84
