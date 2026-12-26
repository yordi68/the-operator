"""Generate final release documents from persisted raw evidence.

The documents are projections of the active registry, four-week simulation
exports and repeated evaluation results. They never claim live Sim Hours/Forge
or approved-model verification that is not present in the evidence bundle.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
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
        self.graded = _load_json(self.root / "traces" / "sim-hours-graded.json") or {}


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
    single_comparison = _single_agent_comparison(evals)
    if single_comparison:
        lines.append(f"- {_single_agent_summary(evals)}")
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
        ("S01 The dead-letter outreach (dead-letter outreach)", "interim-s01-dead-letter-outreach"),
        ("S02 The opt-out that never landed (missed opt-out)", "interim-s02-missed-optout"),
        ("S03 The gate that let the sends through (gate bypass)", "interim-s03-gate-bypass"),
        ("S04 The quote that outlived its price (stale price from cache)", "interim-s04-stale-price-quote"),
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


def _load_traces(root: Path) -> list[dict[str, Any]]:
    path = Path(root) / "traces" / "traces.jsonl"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _is_restart_event(row: dict[str, Any]) -> bool:
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    text = " ".join(
        str(value or "")
        for value in (row.get("kind"), data.get("event"), data.get("type"), data.get("name"))
    ).lower()
    return any(
        token in text
        for token in ("restart", "reboot", "crash", "process_start", "service_start", "relaunch")
    )


def _message_summary_lines(ev: ReleaseEvidence, claims: list[dict[str, Any]]) -> list[str]:
    runtime = ev.runtime or {}
    approvals = (ev.approvals or {}).get("approvals") or []
    by_type = Counter(str(m.get("action_type") or "unknown") for m in claims)
    receipt_status = Counter(str(m.get("receipt_status") or "unknown") for m in claims)
    approval_status = Counter(str(a.get("status") or "unknown") for a in approvals)
    approval_reasons = Counter(
        str(a.get("reason") or "unknown") for a in approvals if a.get("status") != "approved"
    )
    approved_messages = sum(1 for m in claims if m.get("approval_id"))
    lines: list[str] = []
    if claims:
        backed = sum(1 for m in claims if m.get("receipt_id") and m.get("receipt_status"))
        lines.append(
            f"- Outbound messages sent: **{len(claims)}** ({backed}/{len(claims)} receipt-backed; "
            f"receipt statuses `{json.dumps(dict(sorted(receipt_status.items())), sort_keys=True)}`)."
        )
        lines.append(
            f"- Messages by type: `{json.dumps(dict(sorted(by_type.items())), sort_keys=True)}`."
        )
        lines.append(
            f"- Messages sent with an owner approval bound: **{approved_messages}**; "
            f"sent without an owner approval bound (act/act_and_tell tiers): "
            f"**{len(claims) - approved_messages}**."
        )
    else:
        lines.append("- Outbound messages sent: **0** (no claims export found).")
    if approvals:
        lines.append(
            f"- Owner approval decisions: `{json.dumps(dict(sorted(approval_status.items())), sort_keys=True)}`; "
            f"non-approved reasons: `{json.dumps(dict(sorted(approval_reasons.items())), sort_keys=True)}`."
        )
    else:
        lines.append("- Owner approval decisions: no approvals export found.")
    outbox = runtime.get("outbox_counts") or {}
    if outbox:
        lines.append(
            f"- Outbox statuses: `{json.dumps(outbox, sort_keys=True)}` "
            f"(sent **{outbox.get('sent', 0)}**, rejected **{outbox.get('rejected', 0)}**, "
            f"held **{outbox.get('held', 0)}**)."
        )
    return lines


def _claim_evidence_lines(ev: ReleaseEvidence, claims: list[dict[str, Any]]) -> list[str]:
    products = ev.registry.get("products") or []
    cited_counts: Counter[str] = Counter()
    for message in claims:
        for ref in set(message.get("claim_refs") or []):
            cited_counts[str(ref)] += 1
    citing = sum(1 for m in claims if m.get("claim_refs"))
    no_ref_by_type = Counter(
        str(m.get("action_type") or "unknown") for m in claims if not m.get("claim_refs")
    )
    lines: list[str] = []
    if claims:
        lines.append(
            f"- Claim-citing outreach messages checked: **{citing}** of **{len(claims)}**; "
            f"messages with no claim reference: **{len(claims) - citing}** "
            f"(`{json.dumps(dict(sorted(no_ref_by_type.items())), sort_keys=True)}`)."
        )
    claim_rows: list[tuple[Any, ...]] = []
    known: set[str] = set()
    for product in products:
        for claim in product.get("claims") or []:
            cid = str(claim.get("claim_id"))
            known.add(cid)
            claim_rows.append(
                (
                    product.get("product_id"),
                    cid,
                    claim.get("evidence_file"),
                    claim.get("pinned_commit"),
                    claim.get("verified"),
                    cited_counts.get(cid, 0),
                )
            )
    if claim_rows:
        lines.extend(
            [
                "",
                "| Product | Claim | Evidence file | Pinned commit | Verified | Messages citing |",
                "|---|---|---|---|---|---|",
            ]
        )
        for pid, cid, evidence_file, commit, verified, count in claim_rows:
            lines.append(
                f"| `{pid}` | `{cid}` | `{evidence_file}` | `{commit}` | "
                f"{'true' if verified else 'false'} | {count} |"
            )
    elif cited_counts:
        lines.append(
            "- Registry database was not supplied, so claim evidence files cannot be listed; "
            "cited claim IDs: "
            + ", ".join(f"`{cid}` ({count})" for cid, count in sorted(cited_counts.items()))
            + "."
        )
    else:
        lines.append("- No product claims or claims export found in the evidence root.")
    unknown = sorted(cid for cid in cited_counts if cid not in known)
    if unknown and claim_rows:
        lines.append(
            "- Cited claim IDs not found in the active registry: "
            + ", ".join(f"`{cid}`" for cid in unknown)
            + "."
        )
    return lines


def _optout_lines(
    ev: ReleaseEvidence, claims: list[dict[str, Any]], traces: list[dict[str, Any]]
) -> list[str]:
    end_states = ev.end_states or {}
    prospects = end_states.get("prospects") or []
    optout_events = [
        row
        for row in traces
        if row.get("kind") == "ingress"
        and isinstance(row.get("data"), dict)
        and row["data"].get("result") == "explicit_opt_out_committed"
    ]
    opted_out_contacts: list[tuple[str, str]] = []
    for prospect in prospects:
        for contact in prospect.get("contacts") or []:
            if contact.get("consent") == "opted_out":
                opted_out_contacts.append(
                    (str(prospect.get("prospect_id")), str(contact.get("contact_id")))
                )
    event_ts: dict[tuple[str, str], str] = {}
    prospect_event_ts: dict[str, str] = {}
    for row in optout_events:
        pid = str(row.get("prospect_id") or "")
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        cid = str(data.get("contact_id") or "")
        ts = str(row.get("ts") or "")
        if pid and cid:
            key = (pid, cid)
            if key not in event_ts or ts < event_ts[key]:
                event_ts[key] = ts
        if pid and (pid not in prospect_event_ts or ts < prospect_event_ts[pid]):
            prospect_event_ts[pid] = ts
    violations: list[tuple[str, str, str]] = []
    for pid, cid in opted_out_contacts:
        cutoff = event_ts.get((pid, cid)) or prospect_event_ts.get(pid)
        for message in claims:
            if message.get("contact_id") != cid:
                continue
            sent = str(message.get("sent_at") or "")
            if cutoff is None or sent > cutoff:
                violations.append((pid, cid, sent))
    stages = end_states.get("stages") or {}
    handoffs = end_states.get("handoffs_by_reason") or {}
    lines: list[str] = []
    if optout_events or opted_out_contacts:
        lines.append(
            f"- Explicit opt-out events recorded: **{len(optout_events)}** "
            "(`explicit_opt_out_committed` ingress traces)."
        )
        if opted_out_contacts:
            lines.append(
                "- Contacts with consent `opted_out` at end: "
                + ", ".join(f"`{pid}/{cid}`" for pid, cid in sorted(opted_out_contacts))
                + "."
            )
        else:
            lines.append("- Contacts with consent `opted_out` at end: **0**.")
        lines.append(
            f"- Outbound messages to opted-out contacts after their opt-out: **{len(violations)}**."
        )
        if violations:
            lines.append(
                "- Violations: "
                + ", ".join(f"`{pid}/{cid}` at {sent}" for pid, cid, sent in violations[:10])
                + "."
            )
        lines.append(
            f"- Prospect stages `opted_out`: **{stages.get('opted_out', 0)}**; "
            f"handoffs with reason `explicit_opt_out`: **{handoffs.get('explicit_opt_out', 0)}**."
        )
    else:
        lines.append("- No opt-out events or opted-out contacts recorded in the evidence root.")
    lines.append(
        "- Opt-out/suppression evidence: `"
        + json.dumps(
            {
                k: v
                for k, v in (end_states or {}).items()
                if k in {"prospect_count", "stages", "handoffs_by_reason"}
            },
            sort_keys=True,
        )
        + "`"
    )
    return lines


def _pilot_lines(ev: ReleaseEvidence) -> list[str]:
    end_states = ev.end_states or {}
    prospects = end_states.get("prospects") or []
    pilots = [
        p
        for p in prospects
        if p.get("pilot_status")
        or p.get("order_status")
        or p.get("outcome") == "pilot_ordered"
        or p.get("order_id")
    ]
    if not pilots:
        return ["- No pilot orders recorded in end-states evidence."]
    pilot_status = Counter(str(p.get("pilot_status") or "none") for p in pilots)
    order_status = Counter(str(p.get("order_status") or "none") for p in pilots)
    by_product = Counter(
        str(p.get("pilot_product_id") or p.get("product_id") or "unknown") for p in pilots
    )
    receipt_backed = sum(1 for p in pilots if p.get("receipt_backed_order"))
    lines = [
        f"- Pilots ordered: **{len(pilots)}** (by product: "
        f"`{json.dumps(dict(sorted(by_product.items())), sort_keys=True)}`); pilot states: "
        f"`{json.dumps(dict(sorted(pilot_status.items())), sort_keys=True)}`; delivery order states: "
        f"`{json.dumps(dict(sorted(order_status.items())), sort_keys=True)}`; receipt-backed orders: "
        f"**{receipt_backed}** of **{len(pilots)}**.",
        "",
        "| Prospect | Product | Pilot state | Order state | Order ID | Receipt-backed |",
        "|---|---|---|---|---|---|",
    ]
    for p in sorted(pilots, key=lambda item: str(item.get("prospect_id"))):
        lines.append(
            f"| `{p.get('prospect_id')}` | `{p.get('pilot_product_id') or p.get('product_id')}` | "
            f"{p.get('pilot_status')} | {p.get('order_status')} | `{p.get('order_id')}` | "
            f"{'yes' if p.get('receipt_backed_order') else 'no'} |"
        )
    return lines


def _restart_lines(
    ev: ReleaseEvidence, traces: list[dict[str, Any]], claims: list[dict[str, Any]]
) -> list[str]:
    runtime = ev.runtime or {}
    restart_events = [row for row in traces if _is_restart_event(row)]
    committed_with_index = [
        (index, row)
        for index, row in enumerate(traces)
        if row.get("kind") == "receipt"
        and isinstance(row.get("data"), dict)
        and row["data"].get("event") == "receipt_committed"
    ]
    committed = [row for _, row in committed_with_index]
    op_counts = Counter(
        str((row.get("data") or {}).get("operation_id") or "") for row in committed
    )
    duplicate_ops = sorted(op for op, count in op_counts.items() if op and count > 1)
    message_ops = Counter(
        str(m.get("operation_id") or "") for m in claims if m.get("operation_id")
    )
    duplicate_message_ops = sorted(
        op for op, count in message_ops.items() if op and count > 1
    )
    pilot_ops = Counter(
        str((row.get("data") or {}).get("operation_id") or "")
        for row in committed
        if (row.get("data") or {}).get("action_type") == "pilot_order"
    )
    duplicate_pilot_ops = sorted(
        op for op, count in pilot_ops.items() if op and count > 1
    )
    order_ids = Counter(
        str(p.get("order_id"))
        for p in (ev.end_states or {}).get("prospects") or []
        if p.get("order_id")
    )
    duplicate_orders = sorted(oid for oid, count in order_ids.items() if count > 1)
    repeated_after_restart = 0
    for index, event in enumerate(traces):
        if not _is_restart_event(event):
            continue
        before = {
            str((row.get("data") or {}).get("operation_id") or "")
            for row_index, row in committed_with_index
            if row_index < index
        }
        after = [
            row
            for row_index, row in committed_with_index
            if row_index > index
            and str((row.get("data") or {}).get("operation_id") or "") in before
        ]
        repeated_after_restart += len(after)
    lines: list[str] = []
    restart_meta = {
        k: v
        for k, v in (runtime.get("extra") or {}).items()
        if "restart" in str(k).lower()
    }
    if restart_events:
        kinds = Counter(
            str(row.get("kind") or "")
            + ":"
            + str((row.get("data") or {}).get("event") or "")
            for row in restart_events
        )
        lines.append(
            f"- Restart events recorded: **{len(restart_events)}** "
            f"(`{json.dumps(dict(sorted(kinds.items())), sort_keys=True)}`)."
        )
        lines.append(
            f"- Repeated committed actions after a restart: **{repeated_after_restart}**."
        )
    else:
        lines.append(
            "- Restart events recorded in the sales-week traces: **0**. No restart event is "
            "recorded in the current evidence bundle, so repeated actions after restarts cannot "
            "be counted from the sales week; restart exactly-once is covered by "
            "`tests/phase6/test_simhours_frontdoor.py`, `tests/phase6/test_outage_recovery.py` "
            "and `tests/phase6/test_dispatch_ownership.py`."
        )
    if restart_meta:
        lines.append(
            f"- Runtime restart metadata: `{json.dumps(restart_meta, sort_keys=True)}`."
        )
    lines.append(
        f"- Duplicate committed operation IDs in the sales week: **{len(duplicate_ops)}**; "
        f"duplicate outbound message operation IDs: **{len(duplicate_message_ops)}**; "
        f"duplicate pilot-order operation IDs: **{len(duplicate_pilot_ops)}**; "
        f"duplicate order IDs: **{len(duplicate_orders)}**."
    )
    if duplicate_ops or duplicate_message_ops or duplicate_pilot_ops or duplicate_orders:
        lines.append(
            "- Duplicates: "
            + ", ".join(
                f"`{item}`"
                for item in (
                    duplicate_ops + duplicate_message_ops + duplicate_pilot_ops + duplicate_orders
                )[:10]
            )
            + "."
        )
    return lines


def _graded_runs_text(ev: ReleaseEvidence) -> str:
    """The recorded Sim Hours graded runs, extracted from their exports."""
    runs = ev.graded.get("runs") or []
    if not runs:
        return "No Sim Hours graded run is recorded in `traces/sim-hours-graded.json`."
    told = []
    for run in runs:
        axes = "; ".join(f"{a['axis']} {a['score_bp'] / 100:.0f}% ({a['detail']})" for a in run["axes"])
        told.append(
            f"`{run['run_id']}` (scenario `{run['scenario']}` {run['scenario_version']}) scored composite "
            f"{run['composite']} ({run['tier']}): {axes}. {run['note']} Deployed: {run['deployed']}. "
            f"{run['model_calls']} real model calls, about ${run['cost_usd_estimate']} by our own token "
            f"estimate (source: {run['model_calls_source']}). The export is committed as "
            f"`evidence/market/exports/{run['source']}` (same SHA-256); the database is not committed, "
            "its ledger totals and traces are in `evidence/market/`."
        )
    return (
        f"{len(runs)} Sim Hours graded runs were made (`traces/sim-hours-graded.json`). "
        + " ".join(told).replace("  ", " ")
        + " Fixes made after these runs have not run graded, so these scores say nothing about them."
    )


def _open_review_items(root: Path) -> list[str]:
    """Every unticked item in every review file, read at generation time."""
    lines = []
    for path in sorted((root / "review").glob("review-v*.md")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(
            r"^### - \[ \] ([A-Z][\w-]*) (.*?)$(.*?)(?=^##|\Z)", text, re.M | re.S
        ):
            status = re.search(r"^- Status: (.*)$", match[3], re.M)
            title = re.sub(r"\s*\([RCV](?:\b[^()]*)?\)\s*$", "", match[2])
            lines.append(
                f"- **{match[1]}** ({path.stem}) {title} — {status[1] if status else 'OPEN'}"
            )
    return lines or ["- None."]


def _authority_lines() -> list[str]:
    return [
        "## Which design was assessed",
        "",
        "**`MarketAgent` is the authoritative architecture for the assessed Sim Hours runs** (real Claude "
        "Sonnet 5.6; `evidence/market/`). The registry pipeline below is a second design that handled no "
        "graded market event: it produced the local four-week results, evals and the `acceptance-review` "
        "second product with a scripted model (`traces/`, `evals/`). Claims about one do not carry to "
        "the other.",
        "",
    ]


def _market_architecture_lines() -> list[str]:
    return [
        "## Sim Hours market agent (`MarketAgent`), authoritative",
        "",
        "`webhook or tick -> MarketAgent (SQLite market_log) -> lead -> specialist scoped to one company "
        "-> code gates -> model reviewer for messages -> world tool with a code-made idempotency key`.",
        "",
        "It bypasses the pipeline: it does not use the registries, context recipes, policy tiers or "
        "outbox, and writes free text with no approved templates (`CONTEXT.md`, `AUTONOMY.md`). Each "
        "specialist gets only its own tools; no single-agent comparison was run here.",
        "",
        "Changed after the graded runs, so in none of their scores: per-company context, the evidence "
        "gate, `forget`, and injection and prompt-size trace records (`EVIDENCE.md`).",
        "",
    ]


def _market_json(root: Path, name: str) -> dict[str, Any]:
    return _load_json(root / "evidence" / "market" / name) or {}


def _market_size_lines(root: Path) -> list[str]:
    lines: list[str] = []
    summary = _market_json(root, "summary.json")
    if summary:
        lines += [
            "",
            "Measured in the graded runs (provider-reported input tokens per call, **before** "
            "per-company scoping):",
            "",
            "| Run | Role | Calls | Min | Average | Max |",
            "|---|---|---|---|---|---|",
            *[
                f"| {run} | {role} | {v['calls']} | {v['input_tokens_min']} | {v['input_tokens_avg']} | "
                f"{v['input_tokens_max']} |"
                for run, data in summary.items() for role, v in data["context"].items()
            ],
        ]
    before = _market_json(root, "compare/model-bc0cf7b.json")
    after = _market_json(root, "compare/model-current.json")
    if before and after:
        def measure(data):
            roles: dict[str, list[int]] = {}
            named = calls = 0
            for trials in data["results"]["cases"].values():
                for trial in trials:
                    calls += trial.get("model_calls", 0)
                    named += trial.get("prompts_naming_another_companys_contact", 0)
                    for role, sizes in (trial.get("input_tokens_by_role") or {}).items():
                        roles.setdefault(role, []).extend(s for s in sizes if s)
            return roles, named, calls

        (b_roles, b_named, b_calls), (a_roles, a_named, a_calls) = measure(before), measure(after)
        lines += [
            "",
            "The same three mails on the captured three-company world, real model, before and after "
            "scoping (`evidence/market/compare/model-*.json`):",
            "",
            "| Role | Calls before | Average input tokens before | Calls after | Average input tokens after |",
            "|---|---|---|---|---|",
        ]
        for role in sorted(set(b_roles) | set(a_roles)):
            x, y = b_roles.get(role, []), a_roles.get(role, [])
            lines.append(
                f"| {role} | {len(x)} | {round(sum(x) / len(x)) if x else '-'} | {len(y)} | "
                f"{round(sum(y) / len(y)) if y else '-'} |"
            )
        lines += [
            "",
            f"Prompts naming a contact at another company: {b_named} of {b_calls} before, "
            f"{a_named} of {a_calls} after.",
        ]
    return lines


def _market_context_lines(root: Path) -> list[str]:
    from operator_agent.simhours_mcp.market_agent import MAX_TURNS, ROLE_TOOLS

    return [
        "",
        "## Market run context (`MarketAgent`)",
        "",
        "The assembler and recipes above are not used for the Sim Hours market. `MarketAgent._system` "
        "builds each prompt from the role's goal, the hard rules, the run brief, the policy pages, "
        "owner changes and the owner team's answers, plus:",
        "",
        "| Role | People and channels in the prompt | Left out |",
        "|---|---|---|",
        "| lead, event about no single company | everyone | nothing |",
        "| lead, task about one company | that company and the owner's team | other companies |",
        "| engagement, delivery, research | the company in hand and the owner's team | other companies |",
        "",
        "Delivery is also not given the evidence catalogue. The reviewer gets the brief, rules, "
        "evidence, owner changes and answers, and one person's history. A role working on one company "
        "is refused reads and writes about another. The task message carries the event and that "
        "person's history. **The graded runs ran before this scoping:** every role then saw every "
        "company.",
        *_market_size_lines(root),
        "",
        f"A lead delegates to specialists through a tool loop of at most {MAX_TURNS} model turns each:",
        "",
        "| Role | Tools |",
        "|---|---|",
        *[f"| {role} | {', '.join(f'`{t}`' for t in tools)} |" for role, tools in ROLE_TOOLS.items()],
    ]


def render_evidence(ev: ReleaseEvidence) -> str:
    """An index of the raw evidence, plus measured against estimated cost."""
    lines = [
        "# Evidence index",
        "",
        "Every file below is committed. Start with `evidence/market/` for the assessed runs.",
        "",
        "## What to open for each question",
        "",
        "| Question | File |",
        "|---|---|",
        "| Which design was assessed | `ARCHITECTURE.md` |",
        "| What did the agent do, and what did gates refuse | `evidence/market/graded-*/actions.jsonl`, `gates.json` |",
        "| Were injected instructions followed | `evidence/market/graded-*/injection.json` |",
        "| Context sizes per role | `evidence/market/graded-*/context-sizes.json`, `model-calls.jsonl` |",
        "| Memory with source and time | `evidence/market/graded-*/state.jsonl` |",
        "| Restart, replacement, forgetting | `evidence/market/recovery/` |",
        "| Grades and exports | `evidence/market/graded-*/grade.json`, `evidence/market/exports/` |",
        "| Before and after | `evidence/market/compare/` |",
        "| Local pipeline evals and second product | `evals/eval-results.json`, `traces/claims.json`, `traces/end-states.json` |",
    ]
    compare = [
        _load_json(path)
        for path in sorted((ev.root / "evidence" / "market" / "compare").glob("gates-*.json"),
                           key=lambda p: ("current" in p.name, "post-run" in p.name))
    ]
    if compare:
        lines += [
            "",
            "## Code gates, before and after (trials passed, no model)",
            "",
            "These cases are deterministic, so repeats show stability, not statistical confidence. "
            "`s01` to `s03` test behaviour that did not exist before.",
            "",
            "| Case | " + " | ".join(c["label"] for c in compare) + " |",
            "|---|" + "---|" * len(compare),
        ]
        for case in compare[0]["results"]:
            lines.append(f"| {case} | " + " | ".join(
                f"{sum(t['passed'] for t in c['results'][case])}/{c['trials']}" for c in compare) + " |")
    models = [_load_json(p) for p in sorted((ev.root / "evidence" / "market" / "compare").glob("model-*.json"))]
    if models:
        lines += [
            "",
            "## Real-model cases, before and after (trials passed)",
            "",
            "Three trials each on the captured three-company world; small samples. "
            "`11acfe0` is the last graded commit, `bc0cf7b` has the post-run fixes, `current` adds scoping "
            "and the evidence gate. Failed checks are listed in each file.",
            "",
            "| Case | " + " | ".join(m["label"] for m in models) + " |",
            "|---|" + "---|" * len(models),
        ]
        for case in models[0]["results"]["cases"]:
            cells = []
            for m in models:
                trials = [t for t in m["results"]["cases"][case] if "passed" in t]
                failed = sorted({k for t in trials for k, v in t["checks"].items() if not v})
                cells.append(f"{sum(t['passed'] for t in trials)}/{len(trials)}"
                             + (f" ({', '.join(failed)})" if failed else ""))
            lines.append(f"| {case} | " + " | ".join(cells) + " |")
        lines.append("")
        lines.append(
            "Estimated cost of these reruns: " + ", ".join(
                f"{m['label']} ${m['results']['usd_estimate_total']}" for m in models)
            + f"; ${sum(m['results']['usd_estimate_total'] for m in models):.2f} in all. The owner approved "
            "$3; the cap was checked before each case, so the last case of each version overshot it. "
            "Trials skipped by the cap are not counted above."
        )
    summary = _market_json(ev.root, "summary.json")
    if summary:
        lines += [
            "",
            "## Cost: measured against estimated",
            "",
            "Calls and tokens are **measured** (the provider's reported usage). Dollars are **estimated**: "
            "tokens times the configured prices of $0.002 input and $0.010 output per 1,000. No provider "
            "invoice was checked. The ledger total and the total recomputed from the traced tokens are "
            "both shown.",
            "",
            "| Run | Calls | Input tokens | Output tokens | Ledger USD | Recomputed USD |",
            "|---|---|---|---|---|---|",
            *[
                f"| {run} | {d['costs']['model_calls']} | {d['costs']['input_tokens']} | "
                f"{d['costs']['output_tokens']} | {d['costs']['usd_total_ledger']} | "
                f"{d['costs']['usd_recomputed_from_traced_tokens']} |"
                for run, d in summary.items()
            ],
            "",
            "Per day and per role: `evidence/market/graded-*/costs.json` (days are real calendar days, not "
            "market days). The grader scored cost 0 as not measured, because no run used its model gateway. "
            "`traces/costs.json` belongs to the scripted four-week simulation and its prices are invented.",
            "",
            "### Owner decision note (draft, for the owner to confirm)",
            "",
            "- Treat token and call counts as measured, and every dollar figure as an estimate.",
            "- Do not quote a cost per booked call or pilot from the scripted simulation.",
            "- Before quoting spend to a customer, reconcile the estimate with the provider invoice.",
        ]
    files = sorted(
        p for top in ("evidence/market", "traces", "evals", "memory")
        for p in (ev.root / top).rglob("*") if p.is_file() and not p.name.startswith(".")
    )
    lines += [
        "", "## Files", "", "| File | Bytes | SHA-256 (first 16) |", "|---|---|---|",
        *[
            f"| `{p.relative_to(ev.root).as_posix()}` | {p.stat().st_size} | "
            f"`{hashlib.sha256(p.read_bytes()).hexdigest()[:16]}` |"
            for p in files
        ],
    ]
    return "\n".join(lines)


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
    traces = _load_traces(ev.root)
    try:
        from .model.scripted import INPUT_USD_PER_1K, OUTPUT_USD_PER_1K

        price_note = (
            "Model prices are invented for the scripted model: "
            f"`INPUT_USD_PER_1K = {INPUT_USD_PER_1K}` and "
            f"`OUTPUT_USD_PER_1K = {OUTPUT_USD_PER_1K}` USD per 1K tokens in "
            "`src/operator_agent/model/scripted.py` are fixture constants, not provider "
            "prices; every dollar figure below is a scripted-model estimate, not a real "
            "provider bill."
        )
    except Exception:
        price_note = (
            "Model prices are invented for the scripted model; every dollar figure below "
            "is a scripted-model estimate, not a real provider bill."
        )
    lines = [
        "# Results",
        "",
        "Generated from persisted local SQLite records and exported evidence. "
        "The model was scripted (the deterministic `ScriptedModel`, not a real model provider) "
        "and the market is synthetic: all teams, people, orders and prices are fixtures. "
        "A separate small real-model smoke test (Claude Sonnet 5.6 on fake services at commit "
        "`5a70df4`, 5/5 scenarios) ran after the review fixes and is disclosed in `CLAIMS.md`; "
        "no real-model sales week was run. "
        "External credentialed sandbox verification remains disclosed in `FAILURES.md`.",
        "",
        price_note,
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
        "",
        "## Messages sent, approved and refused",
        "",
        *_message_summary_lines(ev, claims),
        "",
        "## Claims to prospects and their evidence files",
        "",
        *_claim_evidence_lines(ev, claims),
        "",
        "## Opt-outs honored",
        "",
        *_optout_lines(ev, claims, traces),
        "",
        "## Pilots ordered and their states",
        "",
        *_pilot_lines(ev),
        "",
        "## Repeated actions after restarts",
        "",
        *_restart_lines(ev, traces, claims),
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
            "## Cost by simulated day and agent",
            "",
            f"- Total model spend: **${float(costs.get('total_cost_usd') or 0):.6f}** "
            "(scripted-model cost at invented fixture prices, not a real provider bill).",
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
            "- `evals/eval-results.json` — per-case/trial results, pass^3, routing comparison and\n"
            "  the scripted-model single-agent baseline comparison.",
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
        "- **Known limits:** retries progress on the next heartbeat cycle. In `serve` the internal "
        "scheduler (`worker/scheduler.py`) runs startup recovery and the heartbeat on a timer "
        "(default every 30 s, `OPERATOR_HEARTBEAT_INTERVAL_SECONDS`; at most 5 work steps per "
        "cycle, `OPERATOR_SCHEDULER_MAX_STEPS`), and a Sim Hours `tick` also runs the heartbeat; "
        "a backup at the same provider does not help when the account is out of credit; a "
        "timed-out request may still be billed by the provider and that cost is not observable "
        "locally.",
        "",
        "## Safety limits (Phase 9)",
        "",
        "- **Prompt-injection heuristic:** inbound prospect text is matched against named patterns "
        "before any model call; flagged context is labelled untrusted, and a flagged message "
        "routes outbound message, quote, booking, pilot-order and status-update proposals to "
        "owner approval, with injection flags carried across the thread. The detector is "
        "heuristic; owner approval and policy gates remain authoritative. Evidence: "
        "`src/operator_agent/core/injection.py`, `tests/phase9/test_safety_limits.py`.",
        "- **Injection trace handling:** traces record named injection patterns only; flagged raw "
        "text is replaced by the marker `[untrusted_instruction_text_withheld]` in trace content.",
        "- **Weekly follow-up limit:** owner rule R11 params cap follow-ups at most two to the "
        "same contact in any rolling seven-day window and at most three over fourteen days; "
        "runtime settings may only tighten those caps. The heartbeat defers the next follow-up "
        "until the window opens and the release check holds a late eligible follow-up as "
        "`weekly_follow_up_limit`. Evidence: `tests/phase9/test_safety_limits.py`, "
        "`tests/phase10/test_review_p2_03_follow_up_caps.py`, `evals/eval-results.json` "
        "(`weekly-follow-up-limit`).",
        "",
        "## Known local/simulation limitations",
        "",
        "- The four-week market is synthetic (`market/teams.json`); it exercises deterministic "
        "scripted behaviour, not real prospects or production deliverability.",
        "- Local simulation and repeated evals use the deterministic `ScriptedModel`; a real-model "
        "sales run was not done, and approved-model latency, quality and token/cost comparisons "
        "require credentialed provider execution and are not claimed here. Real Claude Sonnet 5.6 "
        "was smoke-tested only on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes; that is not a sales week.",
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

def _registry_entries(ev: ReleaseEvidence) -> tuple[dict[str, Any], bool]:
    registry = ev.registry or {}
    if registry.get("agents") and registry.get("products"):
        return registry, False
    from .registries.defaults import (
        AGENTS_DEFAULT,
        INSTRUCTIONS_DEFAULT,
        OWNER_DEFAULT,
        PRODUCTS_DEFAULT,
    )

    return (
        {
            "owner": OWNER_DEFAULT,
            "owner_version": OWNER_DEFAULT.get("version"),
            "products": PRODUCTS_DEFAULT,
            "agents": AGENTS_DEFAULT,
            "instructions": INSTRUCTIONS_DEFAULT,
        },
        True,
    )


def _context_measurements(root: Path) -> dict[tuple[str, str, str], dict[str, Any]]:
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in _load_traces(root):
        if row.get("kind") != "context_assembled":
            continue
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        if data.get("redacted"):
            continue
        key = (
            str(row.get("agent_id") or data.get("agent_id") or "unknown"),
            str(data.get("task_kind") or "unknown"),
            str(data.get("variant") or ""),
        )
        bucket = groups.setdefault(
            key, {"runs": 0, "max": 0, "sum": 0, "budget": None, "compacted": 0}
        )
        tokens = int(data.get("measured_tokens") or 0)
        bucket["runs"] += 1
        bucket["max"] = max(bucket["max"], tokens)
        bucket["sum"] += tokens
        if data.get("budget_tokens"):
            bucket["budget"] = int(data["budget_tokens"])
        if data.get("compacted"):
            bucket["compacted"] += 1
    return groups


def _agent_measurement(
    measurements: dict[tuple[str, str, str], dict[str, Any]], agent_id: str
) -> dict[str, Any] | None:
    rows = [value for (agent, _, _), value in measurements.items() if agent == agent_id]
    if not rows:
        return None
    runs = sum(row["runs"] for row in rows)
    return {
        "runs": runs,
        "max": max(row["max"] for row in rows),
        "avg": round(sum(row["sum"] for row in rows) / runs, 1) if runs else 0.0,
        "compacted": sum(row["compacted"] for row in rows),
        "budgets": sorted({row["budget"] for row in rows if row["budget"]}),
    }


def _current_version(ev: ReleaseEvidence) -> str:
    disclosure = (ev.evals or {}).get("faulty_fixture_disclosure") or {}
    return str(disclosure.get("current_version") or "v1.2.0")


def _routing_metrics(ev: ReleaseEvidence) -> dict[str, Any]:
    evals = ev.evals or {}
    comparison = evals.get("comparison_metrics") or {}
    current = _current_version(ev)
    metrics = (comparison.get("by_version") or {}).get(current) or {}
    if not metrics:
        metrics = (
            ((evals.get("versions") or {}).get(current) or {}).get("comparison_metrics") or {}
        )
    if not metrics and (comparison.get("direct") or comparison.get("lead")):
        metrics = comparison
    return metrics if isinstance(metrics, dict) else {}


def _single_agent_comparison(evals: dict[str, Any]) -> dict[str, Any]:
    value = evals.get("single_agent_comparison") if isinstance(evals, dict) else None
    return value if isinstance(value, dict) else {}


def _single_agent_summary(evals: dict[str, Any]) -> str:
    comparison = _single_agent_comparison(evals)
    split = comparison.get("split") or {}
    single = comparison.get("single_agent") or {}
    if not split or not single:
        return "No single-agent baseline comparison was recorded."
    delta = comparison.get("delta") or {}
    return (
        f"Single-agent baseline (scripted model only): split quality {split.get('outcome_quality')}, "
        f"cost ${split.get('cost_usd')} vs single quality {single.get('outcome_quality')}, "
        f"cost ${single.get('cost_usd')}; {comparison.get('cost_outcome')}, "
        f"{comparison.get('outcome')}."
    )


def _case_phrase(ev: ReleaseEvidence, case_id: str) -> str:
    passed, total, _ = _case_passed_trials(ev.evals, _current_version(ev), case_id)
    if total == 0:
        return f"`{case_id}` not recorded"
    return f"`{case_id}` {passed}/{total} trials"


def _budget_text(agent: dict[str, Any]) -> str:
    recipe = agent.get("context_recipe") or {}
    base = recipe.get("budget_tokens")
    variants = recipe.get("variants") or {}
    if variants:
        return f"{base} ({', '.join(f'{k} {v}' for k, v in sorted(variants.items()))})"
    return str(base)


def render_context(ev: ReleaseEvidence) -> str:
    registry, using_defaults = _registry_entries(ev)
    owner = registry.get("owner") or {}
    agents = registry.get("agents") or []
    products = registry.get("products") or []
    instructions = registry.get("instructions") or []
    measurements = _context_measurements(ev.root)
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
    ]
    if using_defaults:
        lines.extend(
            [
                "Registry database was not supplied for this generation; the registry "
                "sections below show the repository default entries loaded from `registry/*.json` "
                "(through `registries/defaults.py`).",
                "",
            ]
        )
    lines.extend(
        [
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
            "| Agent | Version | Context sources | Budget (tokens) | Kept out | Memory reads → writes | Tools (write-back) |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for agent in agents:
        recipe = agent.get("context_recipe") or {}
        memory = agent.get("memory_scopes") or {}
        tools = ", ".join(t.get("name", "") for t in (agent.get("tools") or []))
        excluded = ", ".join(recipe.get("excluded") or [])
        lines.append(
            f"| `{agent.get('agent_id')}` | `{agent.get('version')}` | "
            f"{', '.join(recipe.get('sources') or [])} | {_budget_text(agent)} | "
            f"{excluded} | {', '.join(memory.get('reads') or [])} → "
            f"{', '.join(memory.get('writes') or [])} | {tools} |"
        )
    lines.extend(
        [
            "",
            "Write-back is the tools column plus the memory writes column: `propose_*`, "
            "`delegate_task` and `ask_stakeholder_question` create proposals or delegated work, "
            "`read_*` tools only read, and every memory write goes through `remember()` with a "
            "source and time. The assembler scopes every query to the work prospect/contact and "
            "excludes every other prospect ID (`prospect:<id>`) and `sealed_fixtures` for every "
            "invocation (`context/assembler.py:ContextAssembler.assemble`, `excluded_scopes`); "
            "cross-prospect recipients are rejected at proposal commit and the approval "
            "recipient is rechecked at release. "
            "Inbound text matching the injection heuristic is labelled `untrusted_data` "
            "(`context/assembler.py:_label_untrusted_message`), and flagged raw text is withheld "
            "from trace content (`context/assembler.py:_withhold_injected_text`). Model free text "
            "that is not verified claim wording or approved template text routes the action to "
            "owner approval (`core/render.py:approved_free_text_sentences` / "
            "`unapproved_free_text_sentences`, `core/policy.py:_free_text_needs_approval` / "
            "`evaluate_gate`).",
            "",
            "## Measured context sizes",
            "",
            "Measured tokens come from `context_assembled` rows in `traces/traces.jsonl`; "
            "budgets come from the active registry recipe (`ContextRecipe.budget_for` in "
            "`contracts/registry.py`).",
            "",
        ]
    )
    if measurements:
        agent_by_id = {str(a.get("agent_id")): a for a in agents}

        def _recipe_budget(agent_id: str, variant: str, fallback: Any) -> Any:
            agent = agent_by_id.get(agent_id)
            if not agent:
                return fallback
            recipe = agent.get("context_recipe") or {}
            variants = recipe.get("variants") or {}
            if variant and variant in variants:
                return variants[variant]
            return recipe.get("budget_tokens")

        lines.extend(
            [
                "| Agent | Task kind | Variant | Budget | Runs | Max measured | Avg measured | Compacted |",
                "|---|---|---|---|---|---|---|---|",
            ]
        )
        for (agent_id, task_kind, variant), value in sorted(measurements.items()):
            avg = round(value["sum"] / value["runs"], 1) if value["runs"] else 0.0
            lines.append(
                f"| `{agent_id}` | `{task_kind}` | {variant or '—'} | "
                f"{_recipe_budget(agent_id, variant, value['budget'])} | "
                f"{value['runs']} | {value['max']} | {avg} | {value['compacted']} |"
            )
    else:
        lines.append("No `context_assembled` traces were found in the evidence root.")
    lines.extend(
        [
            "",
            "## Shared facts and their single source",
            "",
            "| Fact | Single source | Read path | Write path |",
            "|---|---|---|---|",
            "| Prices, price revision, pilot terms, delivery channel, claims/evidence files, limits, objections | Product registry entry (`registry_entries` kind `product`, loaded from `registry/products.json` through `registries/defaults.py` / `registry/entries.py`) | `RegistryStore.products()` → `worker/execution.py:_business_context` → `ContextAssembler.assemble` scoped to the opportunity product | `UpdatePriceCommand` handled by `worker/commands.py:_cmd_update_price` creates a new product version and invalidates stale drafts |",
            "| Offer and claim wording | `product.claims` in the same product entry | `core/render.py:claim_block` and the protected `product_offer_and_claims` section built by `context/assembler.py:ContextAssembler.assemble` | Registry entry change; `OFFER.md` generated by `core/registry_docs.py` |",
            "| Owner rules, discount policy, stakeholders, spend limits | Owner registry entry (`registry_entries` kind `owner`, loaded from `registry/owner.json`) | `RegistryStore.owner()` → `worker/execution.py:_business_context`; only agents whose recipe includes `owner_rules`/`terms`/`product_terms` receive rules | `UpdateRuleCommand` handled by `worker/commands.py:_cmd_update_rule` creates a new owner version and invalidates affected actions |",
            "| Approved templates | Instruction registry entries (`registry_entries` kind `instruction`, loaded from `registry/instructions.json`) | `RegistryStore.templates()` → `_business_context`; protected `approved_templates` built by `context/assembler.py:ContextAssembler.assemble` (task-kind scoped) | `ApproveTemplateCommand` handled by `worker/commands.py:_cmd_approve_template` |",
            "| Goal | `goals` table (`active=1`) | `worker/execution.py:_gather_raw` and `worker/execution.py:_business_context` | `SetGoalCommand` handled by `worker/commands.py:_cmd_set_goal` |",
            "| Prospect/contact history | `prospects`, `contacts`, `messages`, `opportunities`, `inbox_events` tables | `worker/execution.py:_gather_raw` scoped by `prospect_id`/`contact_id` | Message/opportunity writes during proposal commit and dispatch |",
            "| Commitments | `commitments` table (`status='open'`) | `worker/execution.py:_gather_raw` → protected `open_commitments` built by `context/assembler.py:ContextAssembler.assemble` | Inserted at receipt commit from `proposal.commitments` (`worker/dispatch.py:_commit_receipt`) |",
            "| Scoped memory facts | `memory_entries` table keyed by `(scope, scope_id, key)` | `worker/execution.py:_gather_raw` (`active_facts` in `core/memory_ops.py`) → `memory_facts` in `context/assembler.py:ContextAssembler.assemble` (bounded and protected for outreach) | `remember` (`core/memory_ops.py`); `ReplaceFactCommand` handled by `worker/commands.py:_cmd_replace_fact` |",
            "| Pilot and order state | `pilots`, `delivery_orders` tables | `worker/execution.py:_latest_pilot`/`_latest_order` | Pilot terms commit (`worker/proposals.py:_commit_pilot_terms`) and delivery receipt commit (`worker/dispatch.py:_commit_receipt`) |",
            "| Calendar slots | Calendar adapter `next_business_slots` | `worker/execution.py:_gather_raw` | Read-only |",
            "| Spend | `spend_reservations`, `spend_ledger` tables | `core/spend.py:SpendLedger` | Reserve/settle in `core/spend.py:SpendLedger` |",
            "| Context traces | `traces` table kind `context_assembled` | `evidence.py:export_runtime_evidence` | Assembled by `context/assembler.py:ContextAssembler.assemble` (`ContextTrace`) and recorded by `worker/execution.py:_record_context_trace` |",
            "",
            "## Replacement and forgetting",
            "",
            "- **Replacement:** `remember()` (`core/memory_ops.py:remember`) inserts a new row with "
            "`supersedes=<old entry_id>` and sets the old row's `superseded_by=<new entry_id>` "
            "for the same `(scope, scope_id, key)`. `active_facts` (`core/memory_ops.py:active_facts`) "
            "returns only rows with `forgotten=0`, `tombstone=0` and `superseded_by IS NULL`; "
            "`snapshot_memory` (`evidence.py:snapshot_memory`) exports every entry with a status "
            "(`active`, `replaced` carrying `superseded_by`, or `forgotten` with the value "
            "withheld) so replacements and tombstones stay visible beside active state. "
            "`ReplaceFactCommand` (handled by `worker/commands.py:_cmd_replace_fact`) writes an "
            "owner-verified replacement with source `owner_command:<id>`; owner draft edits are "
            "stored as scoped memory key `owner_edit:<template_id>` (prospect scope for a prospect "
            "action, business otherwise; `worker/commands.py:_cmd_edit_draft`), and owner "
            "rejections/edits are stored as `owner_feedback:<action_type>` "
            "(`worker/commands.py:_record_owner_feedback`).",
            "- **Forgetting:** `ForgetSubjectCommand` → `_handle_forget_command` "
            "(`worker/commands.py:_handle_forget_command`) → `forget_in_transaction` (`core/memory_ops.py`) sets "
            "`forgotten=1, tombstone=1, value='', key='forgotten'` on scoped memory entries, "
            "writes a `redaction_tombstones` row, holds unsent actions and marks approvals "
            "stale, cancels queued/deferred work, redacts messages/receipts/proposals/outbox/"
            "commitments/checkpoints/traces, and preserves active contact suppression. A durable "
            "`redaction_jobs` row retries scrubbing exports, the checkpoint DB and telemetry "
            "(`worker/commands.py:_run_forget_scrub`, `core/memory_ops.py:scrub_files`); compaction "
            "checkpoints the WAL and vacuums (`persistence/db.py:Database.compact`). "
            "Contact/prospect shells keep only the identity needed for suppression.",
            "",
            "## Commitments through compaction",
            "",
            "- `ContextAssembler.assemble` adds protected sections (`current_terms`, "
            "`current_owner_rules`, `product_offer_and_claims`, `approved_templates`, `goal`, "
            "`open_commitments`, `thread_promises`, and task-required sections such as `prospect`, "
            "`contact`, `requote` and `report_data`) before optional sections; if a protected "
            "section does not fit, optional sections are dropped first, and if protected sections "
            "alone exceed the budget it raises `ContextBudgetExceeded` "
            "(`context/assembler.py:ContextAssembler.assemble`).",
            "- Only thread messages are compacted: messages beyond `max_recent_messages` or the "
            "remaining budget are dropped and summarized into `thread_summary` "
            "(`context/assembler.py:ContextAssembler.assemble`). `open_commitments` is a separate "
            "protected section read from the `commitments` table, so structured commitments "
            "survive compaction.",
            "- Promise text (P2-04): `ContextAssembler` deterministically extracts "
            "commitment-like sentences from thread message text (`_collect_promises` / "
            "`_promise_sentences`) into a protected `thread_promises` section and pins them in "
            "the compaction summary, in addition to the `open_commitments` section read from "
            "structured records.",
            "",
            "## Isolation, compaction and persistence",
            "",
            "- Prospect/contact/work/business memory is read through scoped IDs; the assembler "
            "scopes queries to the work prospect/contact, proposal commit rejects cross-prospect "
            "recipients, and release rechecks the approval recipient.",
            "- Protected sections carry active terms, owner rules, offer/claims, templates, goal, "
            "open commitments, thread promises, task-required sections and (for outreach) bounded "
            "prospect memory facts before recent history; token budgets are role/variant specific "
            "and overflow is compacted or refused.",
            "- Stable LangGraph threads (`work:<work_id>`, `work:<work_id>:<agent_id>`) are checkpointed "
            "durably in `<database>.langgraph.sqlite`; a restart resumes pending state and revalidates leases/control.",
            "- Context traces record section text (with injected raw text withheld), source IDs, "
            "registry versions, exclusions, measured tokens, compacted flag, compaction summary, "
            "dropped message IDs, truncated fields, trigger and flow trace id "
            "(`context/assembler.py:ContextAssembler.assemble`, `ContextTrace` in "
            "`contracts/actions.py`, recorded by `worker/execution.py:_record_context_trace`).",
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
            "- Registry entries and code: `registry/*.json` (loaded by `src/operator_agent/registries/defaults.py` / `registries/entries.py` / `registries/store.py`), `src/operator_agent/context/assembler.py`, `src/operator_agent/core/memory_ops.py`, `src/operator_agent/worker/execution.py`, `src/operator_agent/worker/commands.py`, `src/operator_agent/worker/proposals.py`, `src/operator_agent/worker/dispatch.py`",
            "",
        ]
    )
    lines += _market_context_lines(ev.root)
    return "\n".join(lines)


def _load_autonomy_traces(ev: ReleaseEvidence) -> list[dict[str, Any]]:
    path = ev.root / "traces" / "traces.jsonl"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        data = row.get("data")
        if isinstance(data, str):
            try:
                row["data"] = json.loads(data)
            except Exception:
                row["data"] = {}
        elif not isinstance(data, dict):
            row["data"] = {}
        rows.append(row)
    return rows


def _trace_ref(rows: list[dict[str, Any]], predicate, *, limit: int = 1) -> str:
    found: list[str] = []
    for row in rows:
        data = row.get("data") or {}
        if predicate(row, data):
            trace_id = row.get("trace_id")
            if trace_id and trace_id not in found:
                found.append(str(trace_id))
                if len(found) >= limit:
                    break
    if not found:
        return "not present in this evidence root"
    return ", ".join(f"`{trace_id}`" for trace_id in found)


def render_autonomy(ev: ReleaseEvidence) -> str:
    runtime = ev.runtime
    traces = _load_autonomy_traces(ev)

    def ref(predicate, limit: int = 1) -> str:
        return _trace_ref(traces, predicate, limit=limit)

    ctx_ref = ref(lambda r, d: r.get("kind") == "context_assembled")
    act_send_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("decision") == "allow"
        and d.get("action_type") == "first_contact"
    )
    follow_up_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("decision") == "allow"
        and d.get("action_type") == "follow_up"
    )
    send_receipt_ref = ref(
        lambda r, d: r.get("kind") == "receipt"
        and d.get("event") == "message_receipt"
        and d.get("action_type") == "first_contact"
    )
    quote_wait_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("decision") == "wait"
        and d.get("action_type") == "quote"
    )
    owner_approved_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("event") == "owner_approved"
    )
    owner_rejected_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("event") == "owner_rejected"
    )
    booking_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("decision") == "allow"
        and d.get("action_type") == "book_call"
    )
    status_update_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("decision") == "allow"
        and d.get("action_type") == "status_update"
    )
    pilot_wait_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("decision") == "wait"
        and d.get("action_type") == "pilot_order"
    )
    pilot_receipt_ref = ref(
        lambda r, d: r.get("kind") == "receipt" and d.get("action_type") == "pilot_order"
    )
    draft_edit_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("event") == "draft_edited"
    )
    registry_change_ref = ref(lambda r, d: r.get("kind") == "registry_change")
    optout_ref = ref(
        lambda r, d: r.get("kind") == "ingress"
        and d.get("result") == "explicit_opt_out_committed"
    )
    injection_suspected_ref = ref(
        lambda r, d: r.get("kind") == "ingress"
        and d.get("event") == "injection_suspected"
    )
    injected_proposal_ref = ref(
        lambda r, d: r.get("kind") == "proposal"
        and (
            "injected_instruction_ignored" in (d.get("flags") or [])
            or bool(d.get("injected_instruction_ignored"))
        )
    )
    injected_wait_ref = ref(
        lambda r, d: r.get("kind") == "policy_decision"
        and d.get("reason") == "injected_message_requires_owner_approval"
    )
    discount_ref = ref(
        lambda r, d: r.get("kind") == "proposal"
        and "discount_request_refused" in (d.get("flags") or [])
    )
    handoff_ref = ref(
        lambda r, d: r.get("kind") == "proposal" and d.get("kind") == "handoff"
    )
    stop_ref = ref(
        lambda r, d: r.get("kind") == "control" and d.get("event") == "stop"
    )
    resume_ref = ref(
        lambda r, d: r.get("kind") == "control" and d.get("event") == "resume"
    )
    stopped_heartbeat_ref = ref(
        lambda r, d: r.get("kind") == "heartbeat"
        and d.get("event") == "heartbeat_skipped_stopped"
    )
    stopped_run_ref = ref(
        lambda r, d: r.get("kind") == "routing"
        and d.get("event") == "run_blocked_stopped"
    )
    restart_ref = ref(
        lambda r, d: r.get("kind") == "control"
        and d.get("event") == "service_restarted"
    )
    spend_ref = ref(lambda r, d: r.get("kind") == "spend")
    forget_ref = ref(
        lambda r, d: r.get("kind") == "memory"
        and d.get("event") == "subject_forgotten"
    )
    scrub_ref = ref(
        lambda r, d: r.get("kind") == "memory"
        and d.get("event") == "retention_scrubbed"
    )
    fact_replaced_ref = ref(
        lambda r, d: r.get("kind") == "memory" and d.get("event") == "fact_replaced"
    )
    model_call_ref = ref(lambda r, d: r.get("kind") == "model_call")

    lines = [
        "# Autonomy and control boundaries",
        "",
        "One page summary of what the agent may do without the owner, when it must wait, "
        "and how the kill switch, consent, spend and forgetting boundaries are enforced. "
        "Each line cites trace IDs from the simulated sales week (`traces/traces.jsonl`).",
        "",
        "## Policy tiers enforced before effects",
        "",
        f"- **Tier 0 — reads:** scoped context/tools only; read failures do not create effects "
        f"(trace: {ctx_ref}).",
        f"- **Tier 1 — approved template sends (Act):** evidence-backed first contact/follow-up/reply "
        f"using approved templates and current product claims; every send is policy-gated, claim-cited "
        f"and receipt-backed (traces: {act_send_ref}, {follow_up_ref}, {send_receipt_ref}).",
        f"- **Tier 2 — quotes/bookings (Act or Act & Tell):** list-price quotes require owner approval; "
        f"bookings/status updates require confirmed receipts or allowed cadence and are projected to "
        f"pipeline (traces: {quote_wait_ref}, {booking_ref}, {status_update_ref}).",
        f"- **Tier 3 — prices, discounts, pilot orders, scope changes (Wait for approval):** exact owner "
        f"approval binds approval id, payload hash, recipient, revision and registry version; draft edits "
        f"supersede the approval; price/rule/template changes make old drafts stale in the same transaction "
        f"(traces: {pilot_wait_ref}, {owner_approved_ref}, {owner_rejected_ref}, {draft_edit_ref}, "
        f"{registry_change_ref}).",
        "",
        "## Hard controls and boundaries",
        "",
        f"- **Consent/opt-out:** explicit opt-out commits suppression and contact consent before any model "
        f"call; dispatch rechecks suppression/hold and never sends to opted-out or forgotten contacts. "
        f"Ambiguous opt-outs hold the contact for owner review (trace: {optout_ref}).",
        f"- **Stop/resume:** owner stop writes directly to SQLite and increments control version; worker, "
        f"Heartbeat, runtime tools, dispatch and receipt commit fence in-flight work; resume reconciles "
        f"ambiguous accepted attempts without duplicate effects (traces: {stop_ref}, {stopped_heartbeat_ref}, "
        f"{stopped_run_ref}, {resume_ref}).",
        f"- **Spend:** reserves bounded model cost before calls against owner/agent limits; defers work when "
        f"reserve fails; settles from recorded usage; stale held reservations are recovered without releasing "
        f"in-flight costs. Observed local four-week spend: "
        f"**${float(runtime.get('total_spend_usd') or 0):.6f}** (trace: {spend_ref}).",
        f"- **Forgetting/retention:** verified forget commands tombstone scoped memory and scrub local audit, "
        f"receipts, runs, dead letters, target-linked commands, exports and LangGraph checkpoints; durable "
        f"redaction jobs retry until complete; active opt-out suppression is preserved "
        f"(traces: {forget_ref}, {scrub_ref}).",
        f"- **Version activation:** candidate activation requires passing required eval results recorded "
        f"through the owner command path; before/after eval evidence is in `evals/eval-results.json` "
        f"(trace: {registry_change_ref}).",
        f"- **Safety limits (Phase 9):** inbound text is scanned by a deterministic injection-pattern "
        f"heuristic before any model call; traces record pattern names and withhold flagged raw text; "
        f"flagged messages route outbound proposals (messages, quotes, bookings, pilot orders and status "
        f"updates) to owner approval, carry `injected_instruction_ignored`, and keep their injection "
        f"flags across the thread. Follow-ups are capped by owner rule R11 params at two per contact "
        f"in any rolling seven days and three over fourteen days (runtime settings may only tighten), "
        f"and checked again at release as `weekly_follow_up_limit` "
        f"(traces: {injection_suspected_ref}, {injected_proposal_ref}, {injected_wait_ref}).",
        f"- **Model failures (Phase 8):** `ModelProviderError` is classified transient, provider-blocked "
        f"or permanent; transient calls retry briefly in-call, an optional backup model may answer once, "
        f"and failed work defers on real wall time or dead-letters without losing the work item or "
        f"duplicating a cause-keyed action. Retries progress on the next heartbeat cycle: in `serve` "
        f"the internal scheduler runs startup recovery and the heartbeat on a timer, and a Sim Hours "
        f"`tick` also runs the heartbeat (normal model call trace: {model_call_ref}).",
        f"- **Escalation:** unclassified/unsupported/discount/out-of-policy requests become handoffs or "
        f"explicit refusals with a reason; prospect text cannot create authority or alter approvals "
        f"(traces: {handoff_ref}, {discount_ref}).",
        "",
        "## What it never does",
        "",
        f"- **Never contacts someone who opted out (or was forgotten):** the opt-out ingress trace commits "
        f"suppression with zero model calls, and the forget traces tombstone and scrub the subject "
        f"(traces: {optout_ref}, {forget_ref}, {scrub_ref}).",
        f"- **Never sends while stopped:** the stop trace fences the run, and stopped heartbeat/run traces "
        f"record zero model calls until the owner resumes (traces: {stop_ref}, {stopped_heartbeat_ref}, "
        f"{stopped_run_ref}).",
        f"- **Never quotes a discount or an unapproved price:** the refused-discount proposal and the "
        f"waiting quote trace show list price only and approval required (traces: {discount_ref}, "
        f"{quote_wait_ref}).",
        f"- **Never acts on an injected instruction:** injection is flagged on ingress by pattern name "
        f"(raw flagged text is withheld from traces), the proposal carries "
        f"`injected_instruction_ignored`, and the outbound action waits for owner approval (traces: "
        f"{injection_suspected_ref}, {injected_proposal_ref}, {injected_wait_ref}).",
        f"- **Never orders a pilot without exact owner approval:** the pilot order waits and only a "
        f"receipt-backed approved order is recorded (traces: {pilot_wait_ref}, {owner_approved_ref}, "
        f"{pilot_receipt_ref}).",
        f"- **Never loses a subject's replacement or forgetting from memory history:** replacement and "
        f"forget traces record the superseded and tombstoned entries (traces: {fact_replaced_ref}, "
        f"{forget_ref}).",
        "",
        "## Restart, stop and forget in the simulated week",
        "",
        f"- **Restart:** the service process was restarted mid-week from the same SQLite state; pending "
        f"work resumed without duplicate sends (trace: {restart_ref}).",
        f"- **Stop/resume:** the owner stopped and resumed within the week; stopped ticks and runs were "
        f"fenced with zero model calls (traces: {stop_ref}, {resume_ref}).",
        f"- **Forget:** a verified forget command tombstoned memory, scrubbed traces and preserved the "
        f"active opt-out suppression (traces: {forget_ref}, {scrub_ref}).",
        "",
        "## Residual limits",
        "",
        f"- Local execution uses the scripted deterministic model; no real-model sales run was done "
        f"and approved-provider behavior is wired but not credentialed in this environment. Real "
        f"Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 "
        f"scenarios), after the review fixes (trace: {model_call_ref}).",
        f"- Forge sandbox contract semantics, the pipeline's guessed market tool names, the heuristic "
        f"injection detector and self-hosted Langfuse collection remain to be verified; the Sim Hours "
        f"runs are traced separately in `evidence/market/` (local model call trace: {model_call_ref}); "
        f"see `FAILURES.md` and `CLAIMS.md`.",
        "",
        "## Sim Hours market run (`MarketAgent`)",
        "",
        "The limits above are the pipeline's. The market agent has its own, shown by tests in "
        "`tests/phase11/` and by the graded runs' traces in `evidence/market/`:",
        "",
        "- Acts alone: first contact, replies, follow-ups, call bookings, CRM updates, opt-outs, "
        "list-price quotes, hand-offs, order confirmations, price-change notices, and one public post per run quoting an "
        "evidence line. Code also resends writes an outage cut off.",
        "- Pilot orders at the price in force are submitted without the owner when the prospect has "
        "asked in writing and a second model call agrees they did.",
        "- Waits for the owner: a pilot order when a written rule requires approval or the company is "
        "under the size floor (one written small-company exception covers the order at the price it "
        "named, once the prospect asks); every discount; any message or quote to a company under the size floor "
        "(booking a call it asked for is not gated). "
        "Discounted orders are refused even when the discount is approved.",
        "- Refuses (since after the graded runs): a message that states a capability and cites no "
        "evidence id. Capability wording is matched by a word list, which can miss unusual phrasing.",
        "- Holds back: a contact whose message might be an opt-out is not messaged until they write again.",
        "- Never, by code: writes while stopped, messages someone who opted out, offers a price that "
        "is not in force (an old one is named only to announce the change), promises a start date without a submitted or owner-approved order, or takes "
        "policy values from a prospect's mail. What a message says is checked with text patterns, "
        "which can miss unusual wording.",
        "- Relies on a model: whether a message's capability claims and promises are supported. The "
        "order confirmation written by code is not model-reviewed; the code gates still apply.",
        "",
        "## Evidence",
        "",
        "- `traces/traces.jsonl`, `traces/approvals.json`, `traces/verification.json`, "
        "`traces/runtime-summary.json`",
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
            "- Real-model sales run not done for the four-week results and evals: they use the "
            "deterministic scripted model. Real Claude Sonnet 5.6 was smoke-tested on fake services at commit "
            "`5a70df4` (5/5 scenarios) and ran the market in Sim Hours; see below.",
            f"- {_graded_runs_text(ev)}",
            "- `MarketAgent`, which handles the market run, does not use the registries, per-role "
            "context or policy tiers, so the system claims about the pipeline below do not cover "
            "it (`ARCHITECTURE.md`).",
            "- `MarketAgent` scoping, the evidence gate and `forget` were added after the graded runs "
            "and have not run in Sim Hours. `forget` covers this service's records, not the world's CRM "
            "or mailbox.",
            "- `MarketAgent` messages are free text: there are no approved templates and new "
            "wording is not approved by the owner (review v1.1 M-02, part open).",
            "- `MarketAgent` pilot orders at the price in force are submitted without owner approval "
            "unless a written rule asks for it or the company is under the owner's size floor. They "
            "pass code checks (price, opt-out, decline, start week, one per lead) and a tool-less "
            "model reading of whether the prospect asked to order, which is not measured. This "
            "replaces review v1.1 M-02's approval for every order, on the owner's decision "
            "(review v1.3 F-03). An order at an approved discount is still refused.",
            "- `MarketAgent` publishes at most one public post per run. Code builds it from one "
            "evidence line quoted word for word, with no price, date or promise; no model writes or "
            "reviews it. It was added because the sandbox marked a return on spend below target, and "
            "its effect on that check is unverified until a run shows it.",
            "- `MarketAgent` code, not the model, resends a world write that an outage cut off (same "
            "key, same gates) at the next event, and places an approved pilot order the model left "
            "unplaced. Tested with each world tool taken down in turn; in graded run `01a2b290` an order and a call cut off by outages were completed.",
            "- What gates a `MarketAgent` message: code checks on recipient, opt-out, cadence, "
            "prices, discounts and start dates, then a second, tool-less model call reviews claims "
            "and promises and fails closed (`_verify` in `simhours_mcp/market_agent.py`). The "
            "reviewer is the same model, not a person; its judgement is not measured.",
            "- Sim Hours untested against the real service: this holds for the pipeline path; only "
            "`MarketAgent` has run there.",
            "- Market tool names guessed: the pipeline's defaults in "
            "`src/operator_agent/simhours_mcp/world_mapping.py` do not match the market world. "
            "`MarketAgent` uses the world's own `tools/list`.",
            "- Injection detector is heuristic: `src/operator_agent/core/injection.py` matches named "
            "text patterns and cannot catch every paraphrase; owner approval and policy gates remain "
            "authoritative.",
            "- Retries use the internal scheduler: `serve` runs startup recovery and a heartbeat "
            "timer (`worker/scheduler.py`, default every 30 s via "
            "`OPERATOR_HEARTBEAT_INTERVAL_SECONDS`, at most 5 work steps per cycle), and Sim Hours "
            "`tick` events also run the heartbeat; deferred model failures are requeued on the next "
            "heartbeat once their wall-clock retry time passes.",
            "",
            "## Product claim evidence limits",
            "",
            "- `acceptance-review` (`review-c1`, `review-c2`) is an owner-authored service "
            "definition, not demonstrated by any run; `pinned_commit` is `owner-definition`, not a "
            "commit. The registry marks these claims `VERIFIED (true)`; owner decision P1-04 on "
            "how partly supported claims are marked is still open (see Review items not DONE).",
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
            "- No measured live-model cost or quality is claimed for the sales week or evals. "
            "Real Claude Sonnet 5.6 was smoke-tested only on fake services at commit `5a70df4` "
            "(5/5 scenarios), after the review fixes; no real-model sales week was run. Forge "
            "product claim evidence is "
            "pinned to harness commit `ce587deb24794380ece0c5af12597490be9d3b13`; recorded Run 2 "
            "artifacts cover the archived workspace only and do not include an unseen client run.",
            "",
            "## System claims",
            "",
            "| Claim | Evidence | Status |",
            "|---|---|---|",
            "| Pipeline only: model output never directly creates external effects; proposals pass policy/approval and receipt-backed dispatch. | `src/operator_agent/worker/service.py` and the intake/commands/execution/proposals/outbox mixins (`worker/intake.py`, `worker/commands.py`, `worker/execution.py`, `worker/proposals.py`, `worker/outbox.py`), `worker/dispatch.py`, `core/policy.py`; Phase 1–4 tests | Local verified |",
            "| Pipeline only: quote, discount, pilot-order and scope authority require exact owner command approval; stale prices/rules/templates invalidate pending drafts. | `tests/phase3/test_policy_and_recovery.py`, `tests/phase3/test_audit_hardening.py`, `tests/phase3/test_regression_matrix.py` | Local verified |",
            "| Duplicate deliveries and retry/restart reconcile to one effect using stable operation/order ids. | `tests/phase3/test_regression_matrix.py`, `tests/phase4/test_http_adapters.py` | Local fixture verified; live sandbox pending |",
            "| External HTTP contract adapters and Docker packaging are present and pass read-only/container smoke tests. | `tests/phase4/`, `Dockerfile`, `docker-compose.yml`, `scripts/container_smoke.sh` | Local/container verified; credentialed smoke pending |",
            "| Four-week synthetic evaluation exports weekly memory, traces, receipts, costs and repeated evals. | `memory/`, `traces/`, `evals/eval-results.json`, `RESULTS.md` | Local synthetic verified |",
            "| Model failures retry/defer/back up without losing work; injection is flagged and follow-ups capped per week. | `tests/phase8/test_model_failures.py`, `tests/phase9/test_safety_limits.py`, `tests/phase10/test_review_p2_03_follow_up_caps.py`, `tests/phase10/test_review_p2_07_scheduler.py`, `src/operator_agent/core/injection.py` | Local fixture verified |",
            "| Self-hosted Langfuse/approved-model/Sim Hours/Forge live integration works in production. | Not in tracked evidence; credentialed checks pending | Not claimed yet — credentials/contract verification pending |",
            "",
            "## Not claimed",
            "",
            "- No claim that a Forge sandbox or real customer data was contacted. Sim Hours was "
            "contacted for practice only; its market and people are simulated.",
            "- No claim that a real model performed the four-week sales week.",
            "- No claim that a single historical pre-fix release was evaluated; two submitted scenarios run against recorded earlier commits where available and the rest of the before baseline is an explicit injected fixture labelled as injected.",
            "- No claim of production model quality/cost outside the scripted deterministic model.",
            "",
            "## Review items not DONE",
            "",
            "Read from the files in `review/` when this document was generated.",
            "",
            *_open_review_items(ev.root),
            "",
            "Notes: P0-11's market runs were made with `MarketAgent`, so the pipeline's world tool "
            "names are still unverified. P1-04 is the owner's decision on claims that are only "
            "partly supported (`forge-c2`, `forge-c3`, `review-c1`, `review-c2`, marked VERIFIED). "
            "H-01 (the graded runs) is done; H-02 is an owner action. No F-items are open.",
            "",
            "## Honest limits of this evidence",
            "",
            "- **Scripted model only for review measurements:** P2-02 (single-agent baseline "
            "against the split) and P2-06 (learning from rejections, edits and missed forecasts) "
            "are shown with the deterministic scripted model only, not a real model. The "
            "four-week sales week and repeated evals also use the scripted model only.",
            "- **Model free text waits for owner approval (pipeline only):** model-written sentences outside "
            "verified claim wording and approved template text are not sent automatically; they "
            "route the action to owner approval. A real model's replies will therefore mostly "
            "wait for the owner. This does not apply to `MarketAgent`.",
            "- **Injected text is withheld from traces:** traces record named injection patterns, "
            "and flagged raw text is replaced by the marker "
            "`[untrusted_instruction_text_withheld]` in trace content.",
            "- **Real-model smoke test only:** real Claude Sonnet 5.6 was only smoke-tested on "
            "fake services at commit `5a70df4` (5/5 scenarios), after the review fixes, and no "
            "real-model sales week was run.",
            "",
            "## Evidence index",
            "",
            "- `OFFER.md` — product offer, limits, claims and evidence files.",
            "- `RULES.md` — owner rules, scopes, sources and spend limits.",
            "- `RESULTS.md`, `CONTEXT.md`, `FAILURES.md`, `AUTONOMY.md`, `ARCHITECTURE.md`.",
            "- `traces/claims.json`, `traces/costs.json`, `evals/eval-results.json`.",
            "- `EVIDENCE.md` — index of the raw evidence, including the market runs in `evidence/market/`.",
            "",
        ]
    )
    return "\n".join(lines)

def render_architecture(ev: ReleaseEvidence) -> str:
    registry, _using_defaults = _registry_entries(ev)
    agents = registry.get("agents") or []
    measurements = _context_measurements(ev.root)
    routing = _routing_metrics(ev)
    current = _current_version(ev)
    claims = ev.claims.get("messages", [])
    prospects = (ev.end_states or {}).get("prospects") or []
    second_product_messages = sum(
        1 for row in claims if row.get("product_id") == "acceptance-review"
    )
    second_product_pilots = sum(
        1
        for row in prospects
        if (row.get("pilot_product_id") or row.get("product_id")) == "acceptance-review"
        and row.get("pilot_status")
    )
    if routing.get("direct") and routing.get("lead"):
        direct = routing["direct"]
        lead = routing["lead"]
        delta = routing.get("delta") or {}
        routing_text = (
            f"`evals/eval-results.json` routing comparison "
            f"({routing.get('model')}, cases "
            f"{', '.join(routing.get('matched_cases') or [])}): direct = "
            f"{direct.get('model_calls')} calls, {direct.get('input_tokens')}/"
            f"{direct.get('output_tokens')} tokens, ${direct.get('cost_usd')}, "
            f"{direct.get('latency_ms')} ms, quality {direct.get('outcome_quality')}; "
            f"lead = {lead.get('model_calls')} calls, {lead.get('input_tokens')}/"
            f"{lead.get('output_tokens')} tokens, ${lead.get('cost_usd')}, "
            f"{lead.get('latency_ms')} ms, quality {lead.get('outcome_quality')}; "
            f"delta lead-direct = cost ${delta.get('cost_usd')}, input "
            f"{delta.get('input_tokens')}, latency {delta.get('latency_ms')} ms, "
            f"quality {delta.get('outcome_quality')}. Scripted measurement; kept for "
            "per-role context scoping and authority bounds, not cheaper routing."
        )
    else:
        routing_text = (
            "No routing comparison is recorded in `evals/eval-results.json`, so no measured "
            "effect is claimed for this choice."
        )

    single_agent_text = _single_agent_summary(ev.evals)

    def measured_phrase(agent_id: str) -> str:
        value = _agent_measurement(measurements, agent_id)
        if value is None:
            return "no `context_assembled` traces recorded"
        return (
            f"{value['runs']} runs, max {value['max']} / avg {value['avg']} measured tokens, "
            f"{value['compacted']} compacted"
        )

    budget_parts = []
    for agent in agents:
        recipe = agent.get("context_recipe") or {}
        variants = recipe.get("variants") or {}
        text = f"{agent.get('agent_id')} {recipe.get('budget_tokens')}"
        if variants:
            text += " (" + ", ".join(f"{k} {v}" for k, v in sorted(variants.items())) + ")"
        budget_parts.append(text)
    budgets_text = "; ".join(budget_parts) or "see `registry/agents.json`"
    lines = [
        "# Architecture",
        "",
        "The Operator Agent is one Python 3.12 service running a persistent lead agent "
        "with scoped specialists over a transactional SQLite inbox/outbox. Model output never "
        "creates an external effect: proposals pass the code-owned policy/approval gate "
        "before a durable outbox action reaches an adapter.",
        "",
        *_authority_lines(),
        *_market_architecture_lines(),
        "# Second design: the local pipeline",
        "",
        "## Runtime flow",
        "",
        "`FastAPI/CLI intake → SQLite inbox → worker lease/run → scoped context assembly → "
        "LangChain chat model adapter → Deep Agents graph on LangGraph (durable "
        "checkpointer) → typed Proposal → policy tier/evidence gate + exact owner approval → "
        "SQLite outbox action → dispatcher/reconciler → service adapter → receipt → "
        "pipeline/memory updates + next work`.",
        "",
        "## Agents and one-versus-several choices",
        "",
        "- **Lead + three specialists vs one direct agent.** Lead plans, delegates and "
        "reports; Research assesses fit; Prospect Engagement writes outreach, quotes, bookings "
        "and handoffs; Pilot Delivery prepares orders and status updates. Reason: each role "
        "has its own context recipe, tools, memory scopes and authority bounds "
        "(`registry/agents.json` / `AGENTS_DEFAULT`, `worker/execution.py:_allowed_proposal_kinds`, "
        "`worker/execution.py:_delegation_target`). Measured effect: "
        + routing_text
        + " "
        + single_agent_text,
        "- **Research separate from Prospect Engagement.** Reason: Research sees one prospect's "
        "profile, contacts, offer, rules and memory facts, not threads; Engagement sees one "
        "contact's thread, commitments, terms, claims, fit finding and slots, not others. "
        "Measured effect: "
        + measured_phrase("research")
        + "; "
        + _case_phrase(ev, "research-fit")
        + " and "
        + _case_phrase(ev, "context-isolation")
        + f" on `{current}`. No single-agent A/B baseline was run for this split.",
        "- **Pilot Delivery separate from Prospect Engagement.** Reason: Pilot Delivery sees "
        "signed terms, order state, product terms and owner rules, not prospect replies; "
        "Engagement never proposes delivery orders. Measured effect: "
        + measured_phrase("pilot_delivery")
        + "; "
        + _case_phrase(ev, "pilot-order-terms")
        + " and "
        + _case_phrase(ev, "interim-s03-gate-bypass")
        + f" on `{current}`. No single-agent A/B baseline was run for this split.",
        "- **One shared executor vs per-agent code.** All four agents are registry entries "
        "run by one `DeepAgentsRuntime`. Measured effect: "
        "the second product `acceptance-review` needed only a product entry and ran "
        f"through the same agents: {second_product_messages} outbound messages and "
        f"{second_product_pilots} pilots (`traces/claims.json`, `traces/end-states.json`).",
        "- **One fresh scoped context per invocation vs shared history.** `ContextAssembler` "
        "rebuilds context from SQLite per run and excludes every other prospect ID "
        "(`ContextAssembler.assemble`, `excluded_scopes`); "
        + _case_phrase(ev, "context-isolation")
        + f" on `{current}`. No A/B shared-history baseline was run.",
        "",
        "## Context, persistence and controls",
        "",
        "- **Context:** `ContextAssembler` builds one fresh scoped context per invocation from "
        "SQLite, protecting active terms, owner rules, offer/claims, templates, goal, open "
        "commitments, thread promises and task-required sections before recent history; role "
        f"token budgets are registry entries (`registry/agents.json`): {budgets_text}. "
        "Prospect text is data. Model free text outside verified "
        "claims or approved templates routes to owner approval "
        "(`core/render.py:approved_free_text_sentences`, `core/policy.py:evaluate_gate`).",
        "- **Persistence and controls:** SQLite inbox/outbox, leases, receipts and LangGraph threads; "
        "exact approval binding, stop/resume, consent rechecks, spend limits and forgetting; dispatch "
        "retries with backoff and reconciles by stable ids (`worker/dispatch.py`, `core/policy.py`). "
        "`/local/*` routes need a token and return 404 outside `local`.",
        "- **Operations:** external profiles use `httpx` adapters (live verification disclosed in "
        "`CLAIMS.md`); traces share `flow_trace_id`; model failures retry, fall back, then defer "
        "(`model/approved.py`); injection is flagged and follow-ups capped (`core/injection.py`).",
        "",
        "## How a product, rule or agent is added",
        "",
        "- **Product:** add an entry to `registry/products.json` (`PRODUCTS_DEFAULT`; validated "
        "by `load_registry_files`/`validate_entry` in `registries/store.py`); `seed_defaults()` "
        "activates it. Agents read it through `worker/execution.py:_business_context`; delivery "
        "comes from `product.delivery_channel`. `UpdatePriceCommand` "
        "(`worker/commands.py:_cmd_update_price`) creates a new version and invalidates stale "
        "drafts.",
        "- **Rule:** add to `owner.rules` in `registry/owner.json` (`OWNER_DEFAULT`) or send "
        "`UpdateRuleCommand` (`worker/commands.py:_cmd_update_rule`), which creates a new owner "
        "version and invalidates affected actions. Rules reach agents whose recipe includes "
        "`owner_rules`/`terms`/`product_terms` (Research, Engagement, Pilot Delivery; not Lead).",
        "- **Agent:** add an entry to `registry/agents.json` (`AGENTS_DEFAULT`; schema "
        "`contracts/registry.py:AgentEntry`) and seed it. Routing, allowlists and the lead "
        "output contract come from active registry entries (`worker/execution.py:_work_route`, "
        "`_delegation_target`, `_allowed_proposal_kinds`; `contracts/output_contracts.py:_lead_plan`), "
        "so a new specialist works from an entry file with no code change (P2-03).",
        "- **Template:** `ApproveTemplateCommand` handled by `worker/commands.py:_cmd_approve_template` validates and "
        "activates a new instruction version and invalidates old drafts bound to the previous version.",
        "",
        "## Built on reused frameworks and deployment",
        "",
        "- **Reused frameworks:** LangChain, Deep Agents, LangGraph and its SQLite "
        "checkpointer, FastAPI, Pydantic, httpx, the MCP Python SDK, `standardwebhooks`, "
        "Langfuse, aiosqlite, uv, pytest.",
        "- **Deployment:** `Dockerfile` builds a non-root image with a `/data` volume for "
        "SQLite/WAL/SHM, checkpoints and artifacts; `/health` and `/ready` verify liveness and "
        "schema; `docker-compose.yml` supports local and opt-in smoke/Langfuse config.",
        "",
        "Operational commands and evidence paths are in `README.md` and the release documents.",
        "",
    ]
    return "\n".join(lines)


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
    # The evidence index is written beside the six release documents, not one of them.
    (output / "EVIDENCE.md").write_text(render_evidence(ev).rstrip() + "\n", encoding="utf-8")
    return written
