"""Phase 5 evidence snapshots, exports and reconciliation checks."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .core.clock import DeterministicClock
from .persistence.db import Database
from .registries.store import RegistryStore


def _json_or_value(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value) if isinstance(value, str) and value else default
    except Exception:
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _row_dicts(db: Database, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in db.fetch_all(sql, params)]


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    return path


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
    return path


def snapshot_memory(
    db: Database,
    week: int,
    output_root: str | Path,
    *,
    at_iso: str | None = None,
    registry_versions: dict[str, str] | None = None,
) -> Path:
    """Export scoped memory at the end of a simulated week.

    Every entry is included with a status so replacements and forgotten
    tombstones are visible beside the active state: ``active`` entries are
    current, ``replaced`` entries carry ``superseded_by``, and ``forgotten``
    tombstones keep their metadata with the value withheld.
    """
    rows = db.fetch_all(
        "SELECT entry_id, scope, scope_id, key, value, source, source_type, observed_at, "
        "supersedes, superseded_by, forgotten, tombstone, meta FROM memory_entries "
        "ORDER BY scope, scope_id, key, observed_at, rowid"
    )
    entries = []
    status_counts = {"active": 0, "replaced": 0, "forgotten": 0}
    scope_counts: dict[str, int] = {}
    for row in rows:
        entry = dict(row)
        entry["meta"] = _json_or_value(entry.get("meta"), {})
        if entry.get("forgotten") or entry.get("tombstone"):
            status = "forgotten"
            entry["value"] = ""
        elif entry.get("superseded_by"):
            status = "replaced"
        else:
            status = "active"
        entry["status"] = status
        entries.append(entry)
        status_counts[status] += 1
        scope_counts[entry["scope"]] = scope_counts.get(entry["scope"], 0) + 1
    payload = {
        "week": int(week),
        "at": at_iso,
        "entry_count": status_counts["active"],
        "total_entry_count": len(entries),
        "active_entry_count": status_counts["active"],
        "replaced_entry_count": status_counts["replaced"],
        "forgotten_entry_count": status_counts["forgotten"],
        "scope_counts": dict(sorted(scope_counts.items())),
        "scopes": sorted(scope_counts),
        "registry_versions": registry_versions or {},
        "entries": entries,
    }
    return _write_json(
        Path(output_root) / "memory" / f"week-{int(week):02d}.json", payload
    )


def export_runtime_evidence(
    service,
    output_root: str | Path = ".",
    *,
    label: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export traces, receipts, costs, approvals, claims, forecasts and end states."""
    root = Path(output_root)
    db: Database = service.db
    now_iso = service._now_iso()

    traces = _row_dicts(db, "SELECT * FROM traces ORDER BY rowid")
    for row in traces:
        row["data"] = _json_or_value(row.get("data"), {})
    traces_path = _write_jsonl(root / "traces" / "traces.jsonl", traces)

    receipts = _row_dicts(db, "SELECT * FROM receipts ORDER BY rowid")
    for row in receipts:
        row["payload"] = _json_or_value(row.get("payload"), {})
    receipts_path = _write_jsonl(root / "traces" / "receipts.jsonl", receipts)

    cost_rows = _row_dicts(
        db,
        "SELECT day, agent_id, ROUND(COALESCE(SUM(cost_usd),0), 6) AS cost_usd, "
        "COALESCE(SUM(input_tokens),0) AS input_tokens, "
        "COALESCE(SUM(output_tokens),0) AS output_tokens, COUNT(*) AS calls "
        "FROM spend_ledger GROUP BY day, agent_id ORDER BY day, agent_id",
    )
    by_agent: dict[str, dict[str, Any]] = {}
    by_day: dict[str, dict[str, Any]] = {}
    total_cost = 0.0
    for row in cost_rows:
        agent = row["agent_id"] or "unknown"
        day = row["day"] or "unknown"
        by_agent.setdefault(
            agent,
            {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "calls": 0},
        )
        by_day.setdefault(
            day,
            {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "calls": 0},
        )
        for bucket in (by_agent[agent], by_day[day]):
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(row["cost_usd"] or 0), 6)
            bucket["input_tokens"] += int(row["input_tokens"] or 0)
            bucket["output_tokens"] += int(row["output_tokens"] or 0)
            bucket["calls"] += int(row["calls"] or 0)
        total_cost += float(row["cost_usd"] or 0)
    costs = {
        "label": label,
        "at": now_iso,
        "total_cost_usd": round(total_cost, 6),
        "by_day_agent": cost_rows,
        "by_agent": by_agent,
        "by_day": by_day,
    }
    costs_path = _write_json(root / "traces" / "costs.json", costs)

    prospects = _row_dicts(db, "SELECT * FROM prospects ORDER BY prospect_id")
    end_states: list[dict[str, Any]] = []
    for prospect in prospects:
        pid = prospect["prospect_id"]
        opp = db.fetch_one(
            "SELECT * FROM opportunities WHERE prospect_id=? "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (pid,),
        )
        opp = dict(opp) if opp else {}
        contacts = _row_dicts(
            db,
            "SELECT contact_id, name, role, email, consent FROM contacts "
            "WHERE prospect_id=? ORDER BY contact_id",
            (pid,),
        )
        pilot_row = db.fetch_one(
            "SELECT * FROM pilots WHERE prospect_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (pid,),
        )
        pilot = dict(pilot_row) if pilot_row else None
        order_row = db.fetch_one(
            "SELECT * FROM delivery_orders WHERE prospect_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (pid,),
        )
        order = dict(order_row) if order_row else None
        booking_count = int(
            db.fetch_one(
                "SELECT COUNT(*) AS c FROM calendar_bookings WHERE prospect_id=? AND status='confirmed'",
                (pid,),
            )["c"]
        )
        opt_out = int(
            db.fetch_one(
                "SELECT COUNT(*) AS c FROM contact_suppressions WHERE active=1 AND contact_id IN "
                "(SELECT contact_id FROM contacts WHERE prospect_id=?)",
                (pid,),
            )["c"]
        )
        end_states.append(
            {
                "prospect_id": pid,
                "company": prospect["company"],
                "stage": opp.get("stage"),
                "outcome": opp.get("outcome"),
                "handoff_reason": opp.get("handoff_reason"),
                "product_id": opp.get("product_id"),
                "order_id": opp.get("order_id") or (order or {}).get("order_id"),
                "receipt_id": opp.get("receipt_id") or (order or {}).get("receipt_id"),
                "receipt_backed_order": bool(order and order.get("receipt_id")),
                "pilot_status": (pilot or {}).get("status"),
                "pilot_product_id": (pilot or {}).get("product_id"),
                "order_status": (order or {}).get("status"),
                "confirmed_bookings": booking_count,
                "contact_opt_outs": opt_out,
                "contacts": contacts,
            }
        )
    end_states_path = _write_json(
        root / "traces" / "end-states.json",
        {
            "at": now_iso,
            "prospect_count": len(end_states),
            "stages": {
                row["stage"]: int(row["c"])
                for row in db.fetch_all(
                    "SELECT stage, COUNT(*) AS c FROM opportunities GROUP BY stage"
                )
            },
            "handoffs_by_reason": {
                (row["handoff_reason"] or "unspecified"): int(row["c"])
                for row in db.fetch_all(
                    "SELECT handoff_reason, COUNT(*) AS c FROM opportunities "
                    "WHERE handoff_reason IS NOT NULL GROUP BY handoff_reason"
                )
            },
            "prospects": end_states,
        },
    )

    approvals = _row_dicts(db, "SELECT * FROM approvals ORDER BY rowid")
    approvals_path = _write_json(
        root / "traces" / "approvals.json",
        {
            "at": now_iso,
            "approvals": approvals,
            "owner_commands": _row_dicts(
                db, "SELECT * FROM owner_commands ORDER BY rowid"
            ),
        },
    )

    claims_rows = _row_dicts(
        db,
        "SELECT m.message_id, m.contact_id, m.prospect_id, m.subject, m.body, m.sent_at, "
        "m.receipt_id, m.action_type AS message_action_type, o.action_id, o.action_type, "
        "o.operation_id, o.approval_id, o.payload, o.rendered_payload, r.status AS receipt_status "
        "FROM messages m LEFT JOIN outbox_actions o ON o.receipt_id = m.receipt_id "
        "LEFT JOIN receipts r ON r.receipt_id = m.receipt_id "
        "WHERE m.direction='outbound' ORDER BY m.sent_at, m.rowid",
    )
    claims = []
    for row in claims_rows:
        payload = _json_or_value(row.get("payload"), {})
        action_type = row.get("action_type") or row.get("message_action_type") or ""
        claims.append(
            {
                "message_id": row["message_id"],
                "prospect_id": row["prospect_id"],
                "contact_id": row["contact_id"],
                "subject": row["subject"],
                "body": row["body"],
                "sent_at": row["sent_at"],
                "receipt_id": row["receipt_id"],
                "receipt_status": row["receipt_status"],
                "action_id": row.get("action_id"),
                "action_type": action_type,
                "operation_id": row.get("operation_id"),
                "approval_id": row.get("approval_id"),
                "template_id": payload.get("template_id"),
                "product_id": payload.get("product_id"),
                "claim_refs": payload.get("claim_refs") or [],
                "flags": payload.get("flags") or [],
                "policy_tier": payload.get("policy_tier"),
            }
        )
    claims_path = _write_json(
        root / "traces" / "claims.json",
        {"at": now_iso, "message_count": len(claims), "messages": claims},
    )

    forecasts = _row_dicts(db, "SELECT * FROM forecasts ORDER BY created_at, rowid")
    plans = _row_dicts(db, "SELECT * FROM plans ORDER BY created_at, rowid")
    weekly_reports = []
    for row in db.fetch_all(
        "SELECT * FROM proposals WHERE kind='owner_report' ORDER BY created_at, rowid"
    ):
        proposal = _json_or_value(row["payload"], {})
        weekly_reports.append(
            {
                "proposal_id": row["proposal_id"],
                "work_item_id": row["work_item_id"],
                "status": row["status"],
                "created_at": row["created_at"],
                "decided_at": row["decided_at"],
                "payload": proposal.get("payload") or {},
                "free_text": proposal.get("free_text") or "",
            }
        )
    goals = _row_dicts(db, "SELECT * FROM goals ORDER BY created_at, rowid")
    with db.read() as conn:
        report = service._report_data(conn)
    runtime_summary = {
        "label": label,
        "at": now_iso,
        "profile": service.settings.profile,
        "registry_versions": service.registry.version_snapshot(),
        "goal": goals[-1] if goals else None,
        "goal_qualified_calls": report.get("qualified_calls"),
        "goal_progress_ratio": (report.get("goal") or {}).get("progress_ratio")
        if report.get("goal")
        else None,
        "forecast_summary": report.get("forecast_summary"),
        "plans": plans,
        "total_spend_usd": report.get("spend_usd"),
        "delivery_order_count": int(
            db.fetch_one("SELECT COUNT(*) AS c FROM delivery_orders")["c"]
        ),
        "receipt_count": len(receipts),
        "proposal_count": int(db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"]),
        "outbox_counts": {
            row["status"]: int(row["c"])
            for row in db.fetch_all(
                "SELECT status, COUNT(*) AS c FROM outbox_actions GROUP BY status"
            )
        },
        "approval_counts": {
            row["status"]: int(row["c"])
            for row in db.fetch_all(
                "SELECT status, COUNT(*) AS c FROM approvals GROUP BY status"
            )
        },
        "extra": extra_metadata or {},
    }
    forecasts_path = _write_json(
        root / "traces" / "forecasts.json",
        {"at": now_iso, "forecasts": forecasts},
    )
    plans_path = _write_json(
        root / "traces" / "plans.json", {"at": now_iso, "plans": plans}
    )
    reports_path = _write_json(
        root / "traces" / "weekly-reports.json",
        {"at": now_iso, "reports": weekly_reports},
    )
    summary_path = _write_json(
        root / "traces" / "runtime-summary.json", runtime_summary
    )
    return {
        "root": str(root),
        "traces": str(traces_path),
        "receipts": str(receipts_path),
        "costs": str(costs_path),
        "end_states": str(end_states_path),
        "approvals": str(approvals_path),
        "claims": str(claims_path),
        "forecasts": str(forecasts_path),
        "plans": str(plans_path),
        "weekly_reports": str(reports_path),
        "runtime_summary": str(summary_path),
        "forecast_rows": forecasts,
        "plan_rows": plans,
        "runtime_summary_data": runtime_summary,
    }


def _summarize_checks(checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "passed": all(item["passed"] for item in checks),
        "passed_count": sum(1 for item in checks if item["passed"]),
        "failed_count": sum(1 for item in checks if not item["passed"]),
        "checks": checks,
    }


def recompute_goal_and_costs(db: Database) -> dict[str, Any]:
    """Recompute qualified calls and spend totals from persisted records."""
    registry = RegistryStore(db, DeterministicClock())
    rows = db.fetch_all(
        "SELECT b.booking_id, b.prospect_id, o.product_id AS opp_product, p.profile AS prospect_profile "
        "FROM calendar_bookings b JOIN opportunities o ON o.prospect_id = b.prospect_id "
        "JOIN prospects p ON p.prospect_id = b.prospect_id WHERE b.status='confirmed'"
    )
    qualified = 0
    seen: set[str] = set()
    for row in rows:
        if row["booking_id"] in seen:
            continue
        seen.add(row["booking_id"])
        profile = _json_or_value(row["prospect_profile"], {})
        if profile.get("fit") is False or profile.get("not_fit_reason"):
            continue
        product_id = row["opp_product"] or profile.get("need_type") or "forge"
        if product_id == "acceptance_review":
            product_id = "acceptance-review"
        product = registry.get_optional("product", product_id)
        if product is None:
            continue
        budget = int(profile.get("budget_credits", 0) or 0)
        if budget and budget < product.pricing.list_price_credits:
            continue
        qualified += 1
    ledger = db.fetch_all(
        "SELECT day, agent_id, COALESCE(SUM(cost_usd),0) AS cost_usd, "
        "COALESCE(SUM(input_tokens),0) AS input_tokens, "
        "COALESCE(SUM(output_tokens),0) AS output_tokens, COUNT(*) AS calls "
        "FROM spend_ledger GROUP BY day, agent_id ORDER BY day, agent_id"
    )
    total_cost = round(sum(float(row["cost_usd"] or 0) for row in ledger), 6)
    return {
        "qualified_calls": qualified,
        "total_cost_usd": total_cost,
        "costs_by_day_agent": [dict(row) for row in ledger],
    }


def verify_evidence_bundle(
    root: str | Path = ".",
    *,
    db: Database | None = None,
    write_report: bool = True,
    require_evals: bool = True,
) -> dict[str, Any]:
    """Verify exported evidence files and reconcile them to SQLite when available."""
    root = Path(root)
    checks: list[dict[str, Any]] = []

    def check(name: str, condition: bool, detail: Any = None) -> None:
        checks.append(
            {
                "name": name,
                "passed": bool(condition),
                "detail": detail if detail is not None else ("ok" if condition else "failed"),
            }
        )

    market_path = root / "market" / "teams.json"
    check("market_fixture_exists", market_path.is_file(), str(market_path))
    if market_path.is_file():
        try:
            market = json.loads(market_path.read_text(encoding="utf-8"))
            teams = market if isinstance(market, list) else market.get("teams", [])
            check("market_fixture_has_30_plus_teams", len(teams) >= 30, f"{len(teams)} teams")
        except Exception as exc:  # noqa: BLE001
            check("market_fixture_parses", False, type(exc).__name__)

    memory_snapshots = [root / "memory" / f"week-{week:02d}.json" for week in range(1, 5)]
    check(
        "four_weekly_memory_snapshots_exist",
        all(path.is_file() for path in memory_snapshots),
        [str(path) for path in memory_snapshots],
    )
    loaded_memory: list[dict[str, Any]] = []
    for path in memory_snapshots:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            loaded_memory.append(payload)
        except Exception:
            continue
    check(
        "weekly_memory_snapshots_parse",
        len(loaded_memory) == 4,
        f"{len(loaded_memory)} parsed snapshots",
    )

    required_trace_files = [
        "traces.jsonl",
        "receipts.jsonl",
        "costs.json",
        "end-states.json",
        "approvals.json",
        "claims.json",
        "forecasts.json",
        "plans.json",
        "weekly-reports.json",
        "runtime-summary.json",
    ]
    check(
        "trace_exports_exist",
        all((root / "traces" / name).is_file() for name in required_trace_files),
        required_trace_files,
    )

    def load_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    try:
        traces = load_jsonl(root / "traces" / "traces.jsonl")
        receipts = load_jsonl(root / "traces" / "receipts.jsonl")
        check("traces_parse", bool(traces), f"{len(traces)} trace rows")
        check("receipts_parse", bool(receipts), f"{len(receipts)} receipts")
    except Exception as exc:  # noqa: BLE001
        traces, receipts = [], []
        check("jsonl_exports_parse", False, type(exc).__name__)

    end_states = _load_json(root / "traces" / "end-states.json")
    if end_states:
        check(
            "end_states_cover_all_prospects",
            end_states.get("prospect_count", 0) >= 30,
            f"{end_states.get('prospect_count')} prospects",
        )
    else:
        check("end_states_parse", False)

    claims = _load_json(root / "traces" / "claims.json")
    if claims:
        claim_messages = claims.get("messages") or []
        missing_receipts = [
            row.get("message_id")
            for row in claim_messages
            if not row.get("receipt_id") or not row.get("receipt_status")
        ]
        expected_claims = [
            row
            for row in claim_messages
            if row.get("action_type")
            in {"first_contact", "follow_up", "reply", "quote"}
        ]
        missing_claims = [
            row.get("message_id")
            for row in expected_claims
            if not (row.get("claim_refs") or [])
        ]
        check(
            "all_outbound_messages_are_receipt_backed",
            not missing_receipts,
            {"message_count": len(claim_messages), "missing": missing_receipts[:10]},
        )
        check(
            "outbound_capability_messages_cite_registered_claims",
            not missing_claims,
            {"checked": len(expected_claims), "missing": missing_claims[:10]},
        )
    else:
        check("claims_export_parse", False)

    costs = _load_json(root / "traces" / "costs.json")
    if costs:
        recomputed = round(
            sum(float(row.get("cost_usd") or 0) for row in costs.get("by_day_agent", [])),
            6,
        )
        check(
            "cost_totals_reconcile",
            abs(recomputed - float(costs.get("total_cost_usd") or 0)) <= 1e-6,
            {"reported": costs.get("total_cost_usd"), "recomputed": recomputed},
        )
    else:
        check("costs_export_parse", False)

    forecasts = _load_json(root / "traces" / "forecasts.json") or {}
    forecast_rows = forecasts.get("forecasts", [])
    check(
        "forecasts_recorded",
        len(forecast_rows) >= 1,
        f"{len(forecast_rows)} forecast rows",
    )
    invalid_forecast_times = [
        row.get("forecast_id")
        for row in forecast_rows
        if row.get("evaluated_at")
        and row.get("created_at")
        and str(row["created_at"]) > str(row["evaluated_at"])
    ]
    check(
        "forecast_precedes_evaluation",
        not invalid_forecast_times,
        invalid_forecast_times,
    )
    plans = (_load_json(root / "traces" / "plans.json") or {}).get("plans", [])
    check("plans_recorded", len(plans) >= 1, f"{len(plans)} plan rows")

    reports = (_load_json(root / "traces" / "weekly-reports.json") or {}).get(
        "reports", []
    )
    check("weekly_reports_recorded", len(reports) >= 4, f"{len(reports)} reports")

    eval_path = root / "evals" / "eval-results.json"
    if require_evals:
        check("required_evals_exist", eval_path.is_file(), str(eval_path))
        if eval_path.is_file():
            evals = _load_json(eval_path) or {}
            check(
                "required_evals_report_pass_power_k",
                bool(evals.get("versions"))
                and all(
                    _find_pass_power(result) is not None
                    for result in evals.get("versions", {}).values()
                ),
                sorted(evals.get("versions", {}).keys()),
            )

    if db is not None:
        recomputed = recompute_goal_and_costs(db)
        summary = _load_json(root / "traces" / "runtime-summary.json") or {}
        if costs:
            check(
                "cost_totals_match_sqlite",
                abs(
                    recomputed["total_cost_usd"]
                    - float(costs.get("total_cost_usd") or 0)
                )
                <= 1e-6,
                {
                    "sqlite": recomputed["total_cost_usd"],
                    "evidence": costs.get("total_cost_usd"),
                },
            )
        check(
            "goal_qualified_calls_match_sqlite",
            recomputed["qualified_calls"] == int(summary.get("goal_qualified_calls") or -1),
            {
                "sqlite": recomputed["qualified_calls"],
                "evidence": summary.get("goal_qualified_calls"),
            },
        )

    result = _summarize_checks(checks)
    if write_report:
        _write_json(
            root / "traces" / "verification.json",
            {"root": str(root), **result},
        )
    return result


def _load_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _find_pass_power(value: Any) -> Any:
    if isinstance(value, dict):
        for key in ("pass_power_3", "pass_power_k", "pass_power_k_fraction"):
            if key in value:
                return value[key]
        for item in value.values():
            found = _find_pass_power(item)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_pass_power(item)
            if found is not None:
                return found
    return None
