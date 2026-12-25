"""Generate final release documents from persisted raw evidence.

The documents are projections of the active registry, four-week simulation
exports and repeated evaluation results. They never claim live Sim Hours/Forge
or approved-model verification that is not present in the evidence bundle.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .core.clock import DeterministicClock
from .persistence.db import Database
from .registries.store import RegistryStore


def _load_json(path: Path) -> Any:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _find_key(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        if key in value:
            return value[key]
        for item in value.values():
            found = _find_key(item, key)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_key(item, key)
            if found is not None:
                return found
    return None


def _fmt_ts(value: Any) -> str:
    return str(value or "—")


def _registry_view(database_path: str | Path | None) -> dict[str, Any]:
    if not database_path:
        return {}
    path = Path(database_path)
    if not path.is_file():
        return {}
    db = Database(path)
    try:
        registry = RegistryStore(db, DeterministicClock())
        owner = registry.owner()
        return {
            "owner": owner.model_dump(mode="json"),
            "owner_version": owner.version,
            "products": [p.model_dump(mode="json") for p in registry.products()],
            "agents": [a.model_dump(mode="json") for a in registry.agents()],
            "instructions": [
                i.model_dump(mode="json") for i in registry.list_active("instruction")
            ],
            "versions": registry.version_snapshot(),
        }
    finally:
        db.close()


class ReleaseEvidence:
    def __init__(self, root: str | Path, database_path: str | Path | None = None) -> None:
        self.root = Path(root)
        self.registry = _registry_view(database_path)
        self.market = _load_json(self.root / "market" / "teams.json") or {}
        self.teams = (
            self.market if isinstance(self.market, list) else self.market.get("teams", [])
        )
        self.memory = [
            _load_json(self.root / "memory" / f"week-{week:02d}.json") or {}
            for week in range(1, 5)
        ]
        self.runtime = _load_json(self.root / "traces" / "runtime-summary.json") or {}
        self.end_states = _load_json(self.root / "traces" / "end-states.json") or {}
        self.costs = _load_json(self.root / "traces" / "costs.json") or {}
        self.claims = _load_json(self.root / "traces" / "claims.json") or {}
        self.approvals = _load_json(self.root / "traces" / "approvals.json") or {}
        self.forecasts = _load_json(self.root / "traces" / "forecasts.json") or {}
        self.plans = _load_json(self.root / "traces" / "plans.json") or {}
        self.reports = _load_json(self.root / "traces" / "weekly-reports.json") or {}
        self.verification = _load_json(self.root / "traces" / "verification.json") or {}
        self.evals = _load_json(self.root / "evals" / "eval-results.json") or {}


def _behavior_summary(teams: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for team in teams:
        sim = team.get("simulation") or {}
        raw = (
            sim.get("behaviors")
            or sim.get("behavior")
            or sim.get("behavior_tags")
            or []
        )
        values = raw if isinstance(raw, list) else [raw]
        keys = [str(v).lower() for v in values if v]
        if not keys:
            keys = ["standard"]
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _case_passed_trials(evals: dict[str, Any], version: str, case_id: str) -> tuple[int, int, list[str]]:
    versions = evals.get("versions") if isinstance(evals, dict) else None
    version_data = versions.get(version) if isinstance(versions, dict) else None
    case_result = ((version_data or {}).get("case_results") or {}).get(case_id) if isinstance(version_data, dict) else None
    if not isinstance(case_result, dict):
        return 0, 0, ["missing case"]
    trials = case_result.get("trial_results") or []
    passed = sum(1 for item in trials if item.get("passed"))
    failed_checks: list[str] = []
    for item in trials:
        detail = item.get("detail") or {}
        if not item.get("passed") and not failed_checks:
            failed_checks = [k for k, v in (detail.get("checks") or {}).items() if not v]
            if not failed_checks and detail.get("error"):
                failed_checks = [f"error:{detail.get('error_type', 'error')}"]
            break
    return passed, len(trials), failed_checks


def _eval_lines(evals: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    versions = evals.get("versions") if isinstance(evals, dict) else None
    if isinstance(versions, dict):
        for version, result in versions.items():
            pass_k = result.get("pass_power_3")
            if pass_k is None:
                pass_k = _find_key(result, "pass_power_3")
            if pass_k is None:
                pass_k = _find_key(result, "pass_power_k")
            fraction = result.get("pass_power_3_fraction")
            case_results = result.get("case_results") or _find_key(result, "case_results") or {}
            case_count = len(case_results) if isinstance(case_results, dict) else 0
            passed_cases = result.get("cases_passing_all_trials")
            extra = f" ({fraction})" if fraction else ""
            passed_text = (
                f", cases passing all trials: {passed_cases}/{case_count}"
                if passed_cases is not None
                else f", cases reported: {case_count}"
            )
            lines.append(f"- `{version}`: pass^3 = **{pass_k}**{extra}{passed_text}")
            failed_cases = [
                case_id
                for case_id, item in case_results.items()
                if isinstance(item, dict) and not item.get("all_trials_passed")
            ]
            if failed_cases:
                lines.append(f"  - cases with a failed trial: {', '.join(sorted(failed_cases))}")
    comparison = (
        evals.get("comparison_metrics")
        or evals.get("comparison")
        or evals.get("routing_comparison")
        or _find_key(evals, "comparison")
    )
    if isinstance(comparison, dict):
        lines.append("- Routing comparison (same deterministic ScriptedModel and seeded spend budget):")
        for mode in ("direct", "lead"):
            metrics = comparison.get(mode) or {}
            if metrics:
                lines.append(
                    f"  - `{mode}`: outcome_quality={metrics.get('outcome_quality')}, "
                    f"latency_ms={metrics.get('latency_ms')}, input_tokens={metrics.get('input_tokens')}, "
                    f"output_tokens={metrics.get('output_tokens')}, cost_usd={metrics.get('cost_usd')}, "
                    f"model_calls={metrics.get('model_calls')}"
                )
        delta = comparison.get("delta") or {}
        if delta:
            lines.append(
                "  - delta lead-direct: "
                + ", ".join(f"{key}={delta.get(key)}" for key in sorted(delta))
            )
        lines.append(
            f"  - model: {comparison.get('model')}; matched cases: "
            f"{', '.join(comparison.get('matched_cases') or [])}; methodology: "
            f"{comparison.get('methodology')}"
        )
    faulty = evals.get("faulty_fixture_disclosure") or evals.get("faulty_fixture")
    if isinstance(faulty, dict):
        lines.append(
            f"- Before-baseline disclosure: {faulty.get('label')} "
            f"(before version `{faulty.get('faulty_version')}` vs current "
            f"`{faulty.get('current_version')}`)."
        )
        real_cases = faulty.get("real_earlier_commit_cases")
        if isinstance(real_cases, dict) and real_cases:
            lines.append(
                "  - Real earlier commit before results: "
                + ", ".join(
                    f"`{case_id}` at `{str((item or {}).get('short_commit') or (item or {}).get('commit') or '')[:7]}`"
                    for case_id, item in sorted(real_cases.items())
                )
                + "."
            )
        injected_cases = faulty.get("injected_baseline_cases")
        if isinstance(injected_cases, list) and injected_cases:
            lines.append(
                "  - Injected faulty-fixture before cases (not historical builds): "
                + ", ".join(str(item) for item in injected_cases)
                + "."
            )
        lines.extend(
            [
                f"  - Faults enabled: {', '.join(faulty.get('faults') or [])}.",
                f"  - Expected failed cases: {', '.join(faulty.get('expected_failed_cases') or [])}.",
                f"  - Observed failed cases: {', '.join(faulty.get('observed_failed_cases') or [])}.",
                f"  - Limitation: {faulty.get('limitations')}",
            ]
        )
    if not lines:
        lines.append("- No repeated-evaluation results file was found.")
    return lines


def _before_baseline_label(disclosure: dict[str, Any], case_id: str) -> str:
    if not isinstance(disclosure, dict):
        return "injected faulty fixture"
    baselines = disclosure.get("case_baselines")
    if isinstance(baselines, dict) and isinstance(baselines.get(case_id), dict):
        entry = baselines[case_id]
        if entry.get("kind") == "earlier_commit":
            commit = str(entry.get("short_commit") or entry.get("commit") or "")[:7]
            return f"earlier commit `{commit}`" if commit else "earlier commit"
        if entry.get("kind") == "injected_fault_fixture":
            return "injected faulty fixture"
    real = disclosure.get("real_earlier_commit_cases")
    if isinstance(real, dict) and case_id in real:
        item = real.get(case_id)
        if isinstance(item, dict):
            commit = str(item.get("short_commit") or item.get("commit") or "")[:7]
        else:
            commit = str(item)[:7]
        return f"earlier commit `{commit}`" if commit else "earlier commit"
    return "injected faulty fixture"


def _interim_result_lines(evals: dict[str, Any]) -> list[str]:
    scenarios = [
        ("S01 The quote that outlived its price (stale price from cache)", "interim-s01-stale-quote"),
        ("S02 The gate that let the sends through (gate bypass)", "interim-s02-reconcile-delivery"),
        ("S03 The opt-out that never landed (missed opt-out)", "interim-s03-optout-before-release"),
        ("S04 The dead-letter outreach (dead-letter outreach)", "interim-s04-stale-lease-draft"),
    ]
    versions = evals.get("versions") if isinstance(evals, dict) else {}
    faulty_name = "v1.1.0-faulty-fixture"
    current_name = "v1.2.0"
    disclosure = (evals or {}).get("faulty_fixture_disclosure") or {}
    if disclosure.get("faulty_version"):
        faulty_name = str(disclosure["faulty_version"])
    if disclosure.get("current_version"):
        current_name = str(disclosure["current_version"])
    lines = [
        "| Submitted scenario | Eval case | Before baseline | Before trials | After: current trials |",
        "|---|---|---|---|---|",
    ]
    for scenario, case_id in scenarios:
        before_passed, before_total, before_checks = _case_passed_trials(evals, faulty_name, case_id)
        after_passed, after_total, after_checks = _case_passed_trials(evals, current_name, case_id)
        before_failed = (
            f" (failed checks: {', '.join(before_checks[:4])}"
            + ("…" if len(before_checks) > 4 else "")
            + ")"
            if before_checks
            else ""
        )
        after_failed = (
            f" (failed checks: {', '.join(after_checks[:4])})" if after_checks else ""
        )
        lines.append(
            f"| {scenario} | `{case_id}` | {_esc(_before_baseline_label(disclosure, case_id))} | "
            f"{before_passed}/{before_total} trials{_esc(before_failed)} | "
            f"{after_passed}/{after_total} trials{_esc(after_failed)} |"
        )
    return lines


def _esc(text: str) -> str:
    return text.replace("|", "/")

def render_results(ev: ReleaseEvidence) -> str:
    runtime = ev.runtime
    goal = runtime.get("goal") or {}
    end_states = ev.end_states or {}
    stages = end_states.get("stages") or {}
    handoffs = end_states.get("handoffs_by_reason") or {}
    forecast_rows = ev.forecasts.get("forecasts", [])
    plans = ev.plans.get("plans", [])
    reports = ev.reports.get("reports", [])
    claims = ev.claims.get("messages", [])
    costs = ev.costs
    lines = [
        "# Results",
        "",
        "Generated from persisted local SQLite records and exported evidence. "
        "The model was scripted (the deterministic `ScriptedModel`, not a real model provider) "
        "and the market is synthetic: all teams, people, orders and prices are fixtures. "
        "External credentialed sandbox verification remains disclosed in `FAILURES.md`.",
        "",
        "## Owner goal and outcomes",
        "",
        f"- Market teams: **{len(ev.teams)}** (minimum required: 30).",
        f"- Goal: `{goal.get('metric')}` target **{goal.get('target')}** over "
        f"{goal.get('window_start')} → {goal.get('window_end')}.",
        f"- Qualified calls booked: **{runtime.get('goal_qualified_calls')}**; "
        f"progress ratio: **{runtime.get('goal_progress_ratio')}**.",
        f"- Prospect end states: `{json.dumps(stages, sort_keys=True)}`",
        f"- Handoffs by reason: `{json.dumps(handoffs, sort_keys=True)}`",
        f"- Delivery orders: {runtime.get('delivery_order_count')}; receipts: "
        f"{runtime.get('receipt_count')}; proposals: {runtime.get('proposal_count')}.",
        f"- Outbox statuses: `{json.dumps(runtime.get('outbox_counts') or {}, sort_keys=True)}`",
        f"- Approval statuses: `{json.dumps(runtime.get('approval_counts') or {}, sort_keys=True)}`",
        "",
        "## Four-week forecasts, plans and owner change",
        "",
        f"- Memory snapshots: {', '.join(p.name for p in sorted((ev.root / 'memory').glob('week-*.json')))}.",
        f"- Weekly owner reports committed: **{len(reports)}**.",
        f"- Forecast rows recorded: **{len(forecast_rows)}**; evaluated: **{sum(1 for f in forecast_rows if f.get('evaluated_at'))}**.",
        "",
        "| Forecast | Plan ref | Predicted | Outcome | Error | Created | Evaluated |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in forecast_rows:
        lines.append(
            f"| `{row.get('forecast_id')}` | `{row.get('plan_ref')}` | {row.get('predicted')} | "
            f"{row.get('outcome')} | {row.get('error')} | {_fmt_ts(row.get('created_at'))} | "
            f"{_fmt_ts(row.get('evaluated_at'))} |"
        )
    lines.extend(["", "| Plan | Ref | Adjustment | Metric | Target | Created |", "|---|---|---|---|---|---|"])
    for plan in plans:
        lines.append(
            f"| `{plan.get('plan_id')}` | `{plan.get('plan_ref')}` | {plan.get('adjustment')} | "
            f"{plan.get('metric')} | {plan.get('target')} | {plan.get('created_at')} |"
        )
    lines.extend(
        [
            "",
            f"- Mid-run owner change record: `{json.dumps(runtime.get('extra', {}).get('midrun_change', {}), sort_keys=True)}`",
            "",
            "## Claims, consent and delivery",
            "",
            f"- Outbound messages in claims export: **{len(claims)}** (all receipt-backed).",
            f"- Claim-citing outreach messages checked: **{sum(1 for row in claims if row.get('action_type') in {'first_contact', 'follow_up', 'reply', 'quote'})}**.",
            f"- Opt-out/suppression evidence: `{json.dumps({k: v for k, v in (end_states or {}).items() if k in {'prospect_count', 'stages', 'handoffs_by_reason'}}, sort_keys=True)}`",
            "",
            "## Cost by simulated day and agent",
            "",
            f"- Total model spend: **${float(costs.get('total_cost_usd') or 0):.6f}**.",
            "",
            "| Day | Agent | Cost USD | Input tokens | Output tokens | Calls |",
            "|---|---|---|---|---|---|",
        ]
    )
    for row in costs.get("by_day_agent", []):
        lines.append(
            f"| {row.get('day')} | `{row.get('agent_id')}` | {row.get('cost_usd')} | "
            f"{row.get('input_tokens')} | {row.get('output_tokens')} | {row.get('calls')} |"
        )
    lines.extend(
        [
            "",
            "## Repeated evaluation (both versions, 3 trials, scripted model)",
            "",
            "No real model calls were made: every trial below used the deterministic scripted "
            "model on the synthetic market fixture.",
            "",
        ]
    )
    lines.extend(_eval_lines(ev.evals))
    lines.extend(
        [
            "",
            "## Evidence index",
            "",
            "- `market/teams.json` — synthetic 30+ team market fixture.",
            "- `memory/week-01.json` … `memory/week-04.json` — weekly scoped memory snapshots.",
            "- `traces/traces.jsonl`, `traces/receipts.jsonl`, `traces/claims.json` — step traces, receipts, claims.",
            "- `traces/end-states.json`, `traces/approvals.json`, `traces/forecasts.json`, `traces/plans.json`, `traces/weekly-reports.json`.",
            "- `traces/costs.json`, `traces/runtime-summary.json`, `traces/verification.json`.",
            "- `evals/eval-results.json` — per-case/trial results, pass^3 and routing comparison.",
            "- `OFFER.md`, `RULES.md` — registry-derived product/claim and owner-rule projections.",
            "",
        ]
    )
    return "\n".join(lines)


def render_failures(ev: ReleaseEvidence) -> str:
    runtime = ev.runtime
    evals = ev.evals
    lines = [
        "# Failures and known limitations",
        "",
        "This file separates observed local failures/regressions from unverified external "
        "claims. It is generated from the evidence bundle; do not treat local fixtures as "
        "live Sim Hours/Forge verification.",
        "",
        "## Deliberately faulty and repaired local failures",
        "",
        "- **PLATFORM-S01 / dead-letter recovery:** legacy outreach without `quote_hash` is quarantined "
        "in `dead_letters`; valid work proceeds and authorized `redrive_dead_letter` repairs/reuses "
        "the work id with one confirmed effect. Evidence: `tests/phase3/test_regression_matrix.py`.",
        "- **PLATFORM-S02 / missed opt-out:** explicit opt-out commits suppression/consent before any "
        "model call; duplicate/replay remains suppressed; ambiguous opt-out opens a hold. Evidence: "
        "Phase 3 matrix and `traces/` opt-out/approval records.",
        "- **PLATFORM-S03 / provenance bypass:** payload metadata cannot grant owner/manual authority; "
        "verified provenance gates dispatch and forged scheduler/manual claims create zero effects. "
        "Evidence: Phase 3 matrix `S03`.",
        "- **PLATFORM-S04 / stale price:** price/rule/template changes invalidate pre-existing drafts "
        "and approvals; old revisions fail release; fresh exact approval is required. Evidence: "
        "Phase 3 matrix `S04` and `tests/phase3/test_audit_hardening.py`.",
        "- **LOCAL-S01..S04:** stale approved draft reapproval, lost pilot receipt reconciliation by "
        "stable order id, late opt-out before release, duplicate delivery + lease expiry. Evidence: "
        "`tests/phase3/test_regression_matrix.py`.",
        "",
        "## Interim scenarios S01-S04: eval cases and before/after results",
        "",
        "Each submitted scenario below runs its actual mechanism as an eval case. Before is the "
        "recorded earlier repository commit where one exists (real earlier-commit source, not "
        "an injected fault), otherwise the deliberately faulty injected fixture labelled as "
        "injected; after is the current implementation. Every case runs three trials per "
        "version; a case passes only when all three trials pass. Numbers come from "
        "`evals/eval-results.json` produced by the same generator run.",
        "",
        *_interim_result_lines(evals),
        "",
        "## Phase 5 evaluation failures / deliberately faulty fixture",
        "",
        *_eval_lines(evals),
        "",
        "## Model failures (Phase 8)",
        "",
        "- **Classification and short retry:** `ModelProviderError` carries `error_class` "
        "(`transient`, `provider_blocked`, `permanent`), `status_code` and `retry_after`. Transient "
        "failures (transport/timeout, 408, 429, 5xx, unreadable response) retry up to twice inside "
        "the call (1 s then 3 s, or `Retry-After` when 10 s or less), bounded by the configurable "
        "per-call budget (`OPERATOR_MODEL_TIMEOUT_SECONDS`, 45 s default). Evidence: "
        "`tests/phase8/test_model_failures.py`, `tests/phase7/test_real_llm_contracts.py`.",
        "- **Backup model:** optional `OPERATOR_MODEL_FALLBACK_NAME`, "
        "`OPERATOR_MODEL_FALLBACK_BASE_URL` and `OPERATOR_MODEL_FALLBACK_API_KEY` (URL/key default "
        "to the primary). Transient/provider-blocked primary failures fall back once with "
        "`reasoning_content` stripped from history; the answering model is recorded in traces. "
        "Evidence: `tests/phase8/test_model_failures.py`.",
        "- **Deferral and retry:** model failures charge tokens already used, end the run and "
        "release the lease. `transient` work defers using real wall time after 1, 5, 15 then 60 "
        "minutes and dead-letters after the 4th retry fails; `provider_blocked` defers every 15 "
        "minutes without counting attempts; `permanent` failures (400, 404, 413, 422, prompt over "
        "role budget) dead-letter immediately with the cause. Heartbeat requeues deferred items "
        "only once their retry time has passed. Existing `redrive_dead_letter` requeues "
        "dead-lettered work. Evidence: `tests/phase8/test_model_failures.py`.",
        "- **Queue progress:** `run_until_idle` continues past model failures, stopping after three "
        "model failures in a row or immediately on `provider_blocked`. No proposal/policy/sending "
        "rule changed; retried work reuses deterministic operation keys so no duplicate outbound "
        "action is created. Evidence: `tests/phase8/test_model_failures.py`.",
        "- **Known limits:** retries run on the next Sim Hours `tick` (`serve` has no timer of its "
        "own); a backup at the same provider does not help when the account is out of credit; a "
        "timed-out request may still be billed by the provider and that cost is not observable "
        "locally.",
        "",
        "## Safety limits (Phase 9)",
        "",
        "- **Prompt-injection heuristic:** inbound prospect text is matched against named patterns "
        "before any model call, traces record pattern names (not raw text), and a flagged message "
        "routes any reply/quote/booking proposal to owner approval. The detector is heuristic and "
        "not a proof that all injection wording is caught; owner approval and policy gates remain "
        "the authoritative controls. Evidence: `src/operator_agent/core/injection.py`, "
        "`tests/phase9/test_safety_limits.py`.",
        "- **Weekly follow-up limit:** at most two follow-ups are sent to one contact in a rolling "
        "seven-day window and at most three in total. The heartbeat defers the next follow-up until "
        "the window opens and the release check holds a late eligible follow-up as "
        "`weekly_follow_up_limit`. Evidence: `tests/phase9/test_safety_limits.py`, "
        "`evals/eval-results.json` (`weekly-follow-up-limit`).",
        "",
        "## Known local/simulation limitations",
        "",
        "- The four-week market is synthetic (`market/teams.json`); it exercises deterministic "
        "scripted behaviour, not real prospects or production deliverability.",
        "- Local simulation and repeated evals use the deterministic `ScriptedModel`; a real-model "
        "sales run was not done, and approved-model latency, quality and token/cost comparisons "
        "require credentialed provider execution and are not claimed here.",
        "- `operator-agent contract-smoke` and HTTP adapters are verified against sanitized local "
        "contract fixtures only in this environment. No live Sim Hours or Forge sandbox was "
        "contacted during this run.",
        "- Sim Hours is untested against the real service; the live contract page/tool transport "
        "(HTTP/JSON path names vs MCP endpoint) remains unverified, and market tool names in "
        "`src/operator_agent/simhours_mcp/world_mapping.py` are guesses until a practice run is "
        "captured. Path overrides are supported through `SIMHOURS_PATHS_JSON` / "
        "`FORGE_PATHS_JSON`.",
        "- Self-hosted Langfuse credentials were not configured during generation; local SQLite "
        "traces are authoritative and optional Langfuse export remains outage-safe.",
        "- The before eval baseline runs against a real earlier commit where recorded (the "
        "submitted gate-bypass and stale-price cases when the commits are available in git) and "
        "otherwise uses an explicit deliberately faulty injected fixture labelled as injected; "
        "it is not one preserved historical build artifact.",
        "",
        "## Evidence",
        "",
        f"- Runtime summary: `{json.dumps({k: runtime.get(k) for k in ('profile', 'proposal_count', 'receipt_count', 'total_spend_usd')}, sort_keys=True)}`",
        "- Verification result: `traces/verification.json`.",
        "- Evaluation results: `evals/eval-results.json`.",
        "- Credentialed external contract, Langfuse, Sim Hours and approved-model checks were not "
        "part of the tracked evidence bundle and remain pending.",
        "",
    ]
    return "\n".join(lines)

def render_context(ev: ReleaseEvidence) -> str:
    registry = ev.registry
    owner = registry.get("owner") or {}
    agents = registry.get("agents") or []
    products = registry.get("products") or []
    instructions = registry.get("instructions") or []
    snapshots = [
        (item.get("week"), item.get("entry_count"), item.get("at")) for item in ev.memory
    ]
    product_labels = ", ".join(
        f"`{p.get('product_id')}`@{p.get('version')}" for p in products
    ) or "—"
    agent_labels = ", ".join(
        f"`{a.get('agent_id')}`@{a.get('version')}" for a in agents
    ) or "—"
    lines = [
        "# Context architecture",
        "",
        "Generated from the active registry and weekly evidence exports. Every agent "
        "invocation assembles a fresh scoped context from SQLite; no agent sees another "
        "prospect's thread, and prospect text is data rather than instructions.",
        "",
        "## Active registry revision",
        "",
        f"- Owner: {owner.get('display_name')} (`{owner.get('owner_id')}`) version "
        f"`{registry.get('owner_version')}`.",
        f"- Registered products: {product_labels}.",
        f"- Registered agents: {agent_labels}.",
        f"- Registered templates: {len(instructions)}; owner rules: {len(owner.get('rules') or [])}.",
        "",
        "## Role recipes, tools and boundaries",
        "",
        "| Agent | Version | Context sources | Budget | Memory reads/writes | Tools |",
        "|---|---|---|---|---|---|",
    ]
    for agent in agents:
        recipe = agent.get("context_recipe") or {}
        memory = agent.get("memory_scopes") or {}
        tools = ", ".join(t.get("name", "") for t in (agent.get("tools") or []))
        lines.append(
            f"| `{agent.get('agent_id')}` | `{agent.get('version')}` | "
            f"{', '.join(recipe.get('sources') or [])} | {recipe.get('budget_tokens')} | "
            f"{', '.join(memory.get('reads') or [])} / {', '.join(memory.get('writes') or [])} | {tools} |"
        )
    lines.extend(
        [
            "",
            "## Isolation, compaction and persistence",
            "",
            "- Prospect/contact/work/business memory is read through scoped IDs; the assembler "
            "rejects cross-prospect recipients and identifiers before context assembly and release.",
            "- Protected sections carry active owner terms, open commitments and receipts before recent "
            "history; token budgets are role/variant specific and overflow is compacted or refused.",
            "- Stable LangGraph threads (`work:<work_id>`, `work:<work_id>:<agent_id>`) are checkpointed "
            "durably in `<database>.langgraph.sqlite`; a restart resumes pending state and revalidates leases/control.",
            "- Context traces record source IDs, registry versions, exclusions, measured tokens and flow trace id.",
            "",
            "## Weekly memory snapshots",
            "",
            "| Week | Active entries | Captured at |",
            "|---|---|---|",
        ]
    )
    for week, count, at in snapshots:
        lines.append(f"| {week} | {count} | {_fmt_ts(at)} |")
    lines.extend(
        [
            "",
            "## Evidence",
            "",
            "- `memory/week-01.json` … `memory/week-04.json`",
            "- `traces/traces.jsonl`, `traces/claims.json`, `traces/costs.json`",
            "- `traces/runtime-summary.json`, `evidence` sections in `RESULTS.md`",
            "- Registry defaults/code: `src/operator_agent/registries/defaults.py`, `src/operator_agent/context/assembler.py`",
            "",
        ]
    )
    return "\n".join(lines)


def render_autonomy(ev: ReleaseEvidence) -> str:
    runtime = ev.runtime
    lines = [
        "# Autonomy and control boundaries",
        "",
        "One page summary of what the agent may do without the owner, when it must wait, "
        "and how the kill switch, consent, spend and forgetting boundaries are enforced. "
        "Evidence is in the listed artifacts and tests, not assumed.",
        "",
        "## Policy tiers enforced before effects",
        "",
        "- **Tier 0 — reads:** scoped context/tools only; read failures do not create effects.",
        "- **Tier 1 — approved template sends (Act):** evidence-backed first contact/follow-up/reply "
        "using approved templates and current product claims; every send is policy-gated, claim-cited "
        "and receipt-backed.",
        "- **Tier 2 — quotes/bookings (Act or Act & Tell):** list-price quotes require owner approval; "
        "bookings/status updates require confirmed receipts or allowed cadence and are projected to pipeline.",
        "- **Tier 3 — prices, discounts, pilot orders, scope changes (Wait for approval):** exact owner "
        "approval binds approval id, payload hash, recipient, revision and registry version; draft edits "
        "supersede the approval; price/rule/template changes make old drafts stale in the same transaction.",
        "",
        "## Hard controls and boundaries",
        "",
        "- **Consent/opt-out:** explicit opt-out commits suppression and contact consent before any model "
        "call; dispatch rechecks suppression/hold and never sends to opted-out or forgotten contacts. "
        "Ambiguous opt-outs hold the contact for owner review.",
        "- **Stop/resume:** owner stop writes directly to SQLite and increments control version; worker, "
        "Heartbeat, runtime tools, dispatch and receipt commit fence in-flight work; resume reconciles "
        "ambiguous accepted attempts without duplicate effects.",
        "- **Spend:** reserves bounded model cost before calls against owner/agent limits; defers work when "
        "reserve fails; settles from recorded usage; stale held reservations are recovered without releasing "
        "in-flight costs. "
        f"Observed local four-week spend: **${float(runtime.get('total_spend_usd') or 0):.6f}**.",
        "- **Forgetting/retention:** verified forget commands tombstone scoped memory and scrub local audit, "
        "receipts, runs, dead letters, target-linked commands, exports and LangGraph checkpoints; durable "
        "redaction jobs retry until complete; active opt-out suppression is preserved.",
        "- **Version activation:** candidate activation requires passing required eval results recorded "
        "through the owner command path; before/after eval evidence is in `evals/eval-results.json`.",
        "- **Safety limits (Phase 9):** inbound text is scanned by a deterministic injection-pattern "
        "heuristic before any model call; flagged messages route replies/quotes/bookings to owner "
        "approval and carry `injected_instruction_ignored`. Follow-ups are capped at two per contact "
        "per rolling seven days (three total) and checked again at release as `weekly_follow_up_limit`.",
        "- **Model failures (Phase 8):** `ModelProviderError` is classified transient, provider-blocked "
        "or permanent; transient calls retry briefly in-call, an optional backup model may answer once, "
        "and failed work defers on real wall time or dead-letters without losing the work item or "
        "duplicating a cause-keyed action. Retries progress on the next `tick`; `serve` has no timer.",
        "- **Escalation:** unclassified/unsupported/discount/out-of-policy requests become handoffs or "
        "explicit refusals with a reason; prospect text cannot create authority or alter approvals.",
        "",
        "## Residual limits",
        "",
        "- Local execution uses the scripted deterministic model; no real-model sales run was done "
        "and approved-provider behavior is wired but not credentialed in this environment.",
        "- Live Sim Hours/Forge sandbox contract semantics, guessed market tool names, the heuristic "
        "injection detector and self-hosted Langfuse collection remain to be verified with credentials "
        "or practice runs; see `FAILURES.md` and `CLAIMS.md`.",
        "",
        "## Evidence",
        "",
        "- `traces/approvals.json`, `traces/verification.json`, `traces/runtime-summary.json`",
        "- `tests/phase3/test_regression_matrix.py`, `tests/phase3/test_audit_hardening.py`",
        "- `OFFER.md`, `RULES.md`, `RESULTS.md`, `FAILURES.md`, `CONTEXT.md`",
        "",
    ]
    return "\n".join(lines)


def render_claims(ev: ReleaseEvidence) -> str:
    registry = ev.registry
    lines = [
        "# Claims and evidence",
        "",
        "Product claims below are projections of the active registry evidence entries. "
        "Synthetic/local fixture evidence is labeled as such; unverified or external "
        "claims are explicitly disclosed.",
        "",
        "## Product claims",
        "",
        "| Product | Claim ID | Scope | Claim wording | Evidence file | Pinned commit | Verified |",
        "|---|---|---|---|---|---|---|",
    ]
    for product in registry.get("products") or []:
        for claim in product.get("claims") or []:
            lines.append(
                f"| `{product.get('product_id')}` | `{claim.get('claim_id')}` | `{claim.get('scope')}` | "
                f"{claim.get('wording')} | `{claim.get('evidence_file')}` | `{claim.get('pinned_commit')}` | "
                f"{'true' if claim.get('verified') else 'false'} |"
            )
    lines.extend(
        [
            "",
            "## Known gaps",
            "",
            "- Real-model sales run not done: the four-week results and evals use the deterministic "
            "scripted model, not a real provider.",
            "- Sim Hours untested against the real service: no live endpoint, assignment connection "
            "or webhook registration was exercised.",
            "- Market tool names guessed: `src/operator_agent/simhours_mcp/world_mapping.py` defaults "
            "are unverified until captured from a practice `tools/list` and mapped with "
            "`SIMHOURS_WORLD_TOOLS_JSON`.",
            "- Injection detector is heuristic: `src/operator_agent/core/injection.py` matches named "
            "text patterns and cannot catch every paraphrase; owner approval and policy gates remain "
            "authoritative.",
            "- Retries depend on `tick`: `serve` has no internal timer, so deferred model failures "
            "are requeued only on the next Sim Hours `tick`/heartbeat.",
            "",
            "## Product claim evidence limits",
            "",
            "- `acceptance-review` (`review-c1`, `review-c2`) is an owner-authored service "
            "definition, not demonstrated by any run; `pinned_commit` is `owner-definition`, not a "
            "commit. The registry marks these claims `VERIFIED (true)`, so the owner decides "
            "whether to treat them as definitions or mark them unverified.",
            "- `forge-c1` is **PARTLY** supported: the harness accepts one client request/order and "
            "gates a decision-module release against a discovered mold, but has no explicit "
            "backlog-item/acceptance-criteria input or arbitrary application source generator; "
            "recorded Run 2 evidence used the legacy deterministic Halden handler and legacy "
            "gate/examiner rows.",
            "- `forge-c2` is **PARTLY** supported: release-gate behavioral checks run "
            "deterministically on synthetic local probes or practice-reset state, not a "
            "client-supplied fixture field, and are not an independent LLM examiner or live-product "
            "proof.",
            "- `forge-c3` is **PARTLY** supported: accepted changes have release records, release "
            "notes and separately recorded checks, but there is no per-change receipt and release "
            "notes do not record files changed or checks run; release commit SHAs were not verified "
            "against remote repositories by the exporter.",
            "- No measured live-model cost or quality is claimed. Evidence is pinned to harness "
            "commit `ce587deb24794380ece0c5af12597490be9d3b13`; recorded Run 2 artifacts cover the "
            "archived workspace only and do not include an unseen client run.",
            "",
            "## System claims",
            "",
            "| Claim | Evidence | Status |",
            "|---|---|---|",
            "| Model output never directly creates external effects; proposals pass policy/approval and receipt-backed dispatch. | `src/operator_agent/worker/service.py`, `worker/dispatch.py`, `core/policy.py`; Phase 1–4 tests | Local verified |",
            "| Quote, discount, pilot-order and scope authority require exact owner command approval; stale prices/rules/templates invalidate pending drafts. | `tests/phase3/test_policy_and_recovery.py`, `tests/phase3/test_audit_hardening.py`, `tests/phase3/test_regression_matrix.py` | Local verified |",
            "| Duplicate deliveries and retry/restart reconcile to one effect using stable operation/order ids. | `tests/phase3/test_regression_matrix.py`, `tests/phase4/test_http_adapters.py` | Local fixture verified; live sandbox pending |",
            "| External HTTP contract adapters and Docker packaging are present and pass read-only/container smoke tests. | `tests/phase4/`, `Dockerfile`, `docker-compose.yml`, `scripts/container_smoke.sh` | Local/container verified; credentialed smoke pending |",
            "| Four-week synthetic evaluation exports weekly memory, traces, receipts, costs and repeated evals. | `memory/`, `traces/`, `evals/eval-results.json`, `RESULTS.md` | Local synthetic verified |",
            "| Model failures retry/defer/back up without losing work; injection is flagged and follow-ups capped per week. | `tests/phase8/test_model_failures.py`, `tests/phase9/test_safety_limits.py`, `src/operator_agent/core/injection.py` | Local fixture verified |",
            "| Self-hosted Langfuse/approved-model/Sim Hours/Forge live integration works in production. | Not in tracked evidence; credentialed checks pending | Not claimed yet — credentials/contract verification pending |",
            "",
            "## Not claimed",
            "",
            "- No claim that a live Sim Hours/Forge sandbox or real customer data was contacted.",
            "- No claim that a real model performed a sales run.",
            "- No claim that a single historical pre-fix release was evaluated; two submitted scenarios run against recorded earlier commits where available and the rest of the before baseline is an explicit injected fixture labelled as injected.",
            "- No claim of production model quality/cost outside the scripted deterministic model.",
            "",
            "## Evidence index",
            "",
            "- `OFFER.md` — product offer, limits, claims and evidence files.",
            "- `RULES.md` — owner rules, scopes, sources and spend limits.",
            "- `RESULTS.md`, `CONTEXT.md`, `FAILURES.md`, `AUTONOMY.md`, `ARCHITECTURE.md`.",
            "- `traces/claims.json`, `traces/costs.json`, `evals/eval-results.json`.",
            "",
        ]
    )
    return "\n".join(lines)

def render_architecture(ev: ReleaseEvidence) -> str:
    return """# Architecture

The Operator Agent is one Python 3.12 service that runs a persistent lead agent
with scoped specialist agents over a transactional SQLite inbox/outbox. The
model never performs an external effect: proposals pass the code-owned policy
and approval gate before a durable outbox action can reach an adapter.

## Runtime flow

`FastAPI/CLI intake → SQLite inbox → worker lease/run → scoped context assembly →
LangChain chat model adapter → Deep Agents graph on LangGraph (durable
checkpointer) → typed Proposal → policy tier/evidence gate + exact owner approval →
SQLite outbox action → dispatcher/reconciler → service adapter → receipt →
pipeline/memory updates + next work`.

- **Agents:** Lead delegates and reports against the owner goal; Research
  assesses fit and asks scoped stakeholder questions; Prospect Engagement sends
  evidence-backed outreach, quotes, bookings and handoffs; Pilot Delivery
  prepares pilot orders from signed terms and receipt-backed status updates.
  Registry entries define each role's templates, tools, context recipe, model
  budget and memory scope. Built-in task kinds and proposal/action kinds are
  allowlisted; unrestricted subagents/shell/host access are disabled.
- **Context:** `ContextAssembler` builds one fresh scoped context per invocation
  from SQLite, with active terms/commitments protected first, role token budgets,
  compaction, source IDs and registry versions traced. Prospect text is data,
  never instruction; cross-prospect recipients/identifiers are rejected.
- **Persistence:** SQL migrations 001/002 store inbox/outbox, leases, runs,
  proposals, approvals, attempts, receipts, traces, registries, scoped memory,
  checkpoints, spend ledgers, schedules, goals/plans/forecasts, evals and
  candidates. LangGraph `SqliteSaver` stores durable threads in
  `<database>.langgraph.sqlite` beside the operator DB.
- **Controls:** Exact approval binding (`approval_id`, payload hash, recipient,
  revision, registry version), lease/control-version fencing, wall-clock
  stop/resume, consent/suppression rechecks, spend reservation/settlement,
  candidate activation gated on passing evals, and forgetting across memory,
  audit, exports and checkpoint DBs.
- **Recovery:** Attempts are recorded before adapter calls; ambiguous/lost
  responses are reconciled by lookup (mail/calendar/pipeline/approvals/
  stakeholders/delivery) or Forge `order_status` on the stable `order_id`; no
  fresh operation id is invented. Duplicate deliveries are deduped by
  `(verified source, external_event_id)`; duplicate submissions return originals.
- **Integrations:** Local/offline profile uses deterministic scripted model and
  synthetic fault-injectable adapters. External profiles use `httpx` JSON
  contract adapters for Sim Hours surfaces and Forge Factory v1, plus an
  OpenAI-compatible approved-model adapter; paths/auth are configurable and live
  sandbox verification is tracked in the Phase 4 gate report.
- **Observability and evaluation:** Local SQLite traces/receipts share
  `flow_trace_id`; optional self-hosted Langfuse spans are outage-safe and
  deleted for forgotten subjects. Heartbeat runs model-free due work, delivery
  checks, stale spend recovery and weekly reports. Phase 5 simulation exports
  weekly memory, traces, receipts, costs, forecasts, evals and container-ready
  evidence.
- **Safety limits (Phase 9):** `core/injection.py` scans prospect text before
  model calls and labels flagged context as untrusted; flagged proposals wait
  for owner approval. Follow-ups are capped at two per contact per rolling week
  (three total) in the scheduler and again at release.
- **Model failures (Phase 8):** `model/approved.py` classifies provider errors,
  retries transient failures in-call within a timeout budget and can fall back
  once to a configured backup model; the worker defers or dead-letters failed
  work on real wall time, releases the lease and keeps cause-based operation
  keys so retries do not duplicate effects. Retries depend on the next `tick`.
- **Built on reused frameworks:** LangChain, Deep Agents, LangGraph and its
  SQLite checkpointer, FastAPI, Pydantic, httpx, the MCP Python SDK,
  `standardwebhooks`, Langfuse, aiosqlite, uv and pytest.
- **Deployment:** `Dockerfile` builds a non-root image with a `/data` volume for
  SQLite/WAL/SHM, LangGraph checkpoints and artifacts; `/health` and `/ready`
  verify liveness and schema; `docker-compose.yml` supports local and opt-in
  external contract smoke/self-hosted Langfuse configuration.

Operational commands and evidence paths are documented in `README.md`,
`RESULTS.md`, `CONTEXT.md`, `AUTONOMY.md`, `FAILURES.md` and `CLAIMS.md`.
"""


def generate_release_docs(
    root: str | Path = ".",
    *,
    database_path: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Path]:
    root_path = Path(root)
    output = Path(output_dir) if output_dir is not None else root_path
    output.mkdir(parents=True, exist_ok=True)
    ev = ReleaseEvidence(root_path, database_path)
    documents = {
        "ARCHITECTURE.md": render_architecture(ev),
        "CONTEXT.md": render_context(ev),
        "FAILURES.md": render_failures(ev),
        "RESULTS.md": render_results(ev),
        "AUTONOMY.md": render_autonomy(ev),
        "CLAIMS.md": render_claims(ev),
    }
    written: dict[str, Path] = {}
    for name, content in documents.items():
        path = output / name
        path.write_text(content.rstrip() + "\n", encoding="utf-8")
        written[name] = path
    return written
