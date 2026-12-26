"""Build the market-run evidence bundle under ``evidence/market/``.

  extract ARCHIVE OUTPUTS   action traces, context sizes and costs from the archived run databases
  recovery                  restart, replacement and forgetting on the captured practice world

ARCHIVE holds one directory per run database (copied from the server); OUTPUTS holds the run exports.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "evidence" / "market"
# label -> (archive directory, run id)
RUNS = {
    "graded-74": ("practice-2", "01a2ad8d-4b97-7539-bb5f-f63f9d5e0545"),
    "graded-79": ("graded-79", "01a2b0b6-2c17-72aa-85d1-9ebdacf61323"),
    "graded-92": ("graded-92", "01a2b1cf-9dc8-7137-9ab7-3a43226a291a"),
    "graded-85": ("graded-85", "01a2b290-89b2-7776-98e0-5a66a3aa6c70"),
}
PRICES = (0.002, 0.010)  # the deployment's configured USD per 1k tokens; not a provider invoice


def dump(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


def lines(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in rows))


def table(conn, name):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone():
        return []
    return [dict(r) for r in conn.execute(f"SELECT * FROM {name}")]


def extract(archive: Path, outputs: Path) -> None:
    from operator_agent.core.injection import detect_injection
    from operator_agent.simhours_mcp.market_rules import offers, parse_products, states_capability

    summary = {}
    for label, (directory, run_id) in RUNS.items():
        conn = sqlite3.connect(f"file:{archive / directory / 'operator.sqlite'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        traces = []
        for row in sorted(table(conn, "traces"), key=lambda r: (r["ts"], r["seq"] or 0)):
            data = json.loads(row["data"])
            if data.get("run_id") == run_id:
                traces.append({"ts": row["ts"], **data})
        target = OUT / label
        actions = [
            t for t in traces
            if t.get("event") in ("market_write_refused", "market_delegation")
            or (t.get("event") == "market_tool" and t.get("write"))
        ]
        lines(target / "actions.jsonl", actions)
        calls = [t for t in traces if t.get("event") == "market_model_call"]
        lines(target / "model-calls.jsonl", [
            {k: c.get(k) for k in ("ts", "event_id", "role", "input_tokens", "output_tokens",
                                   "cost_usd", "action", "context")}
            for c in calls
        ])
        roles = defaultdict(list)
        for call in calls:
            roles[call["role"]].append(call)
        sizes = {
            role: {
                "calls": len(group),
                "input_tokens_min": min(c["input_tokens"] for c in group),
                "input_tokens_avg": round(sum(c["input_tokens"] for c in group) / len(group)),
                "input_tokens_max": max(c["input_tokens"] for c in group),
                "output_tokens_avg": round(sum(c["output_tokens"] for c in group) / len(group)),
            }
            for role, group in sorted(roles.items())
        }
        dump(target / "context-sizes.json", sizes)

        spend = [r for r in table(conn, "market_spend") if r.get("run_id", run_id) == run_id]
        by_day_role = defaultdict(lambda: {"calls": 0, "usd_estimate": 0.0})
        for r in spend:
            cell = by_day_role[(r["day"], r["role"])]
            cell["calls"] += 1
            cell["usd_estimate"] += r["cost_usd"]
        tokens = (sum(c["input_tokens"] for c in calls), sum(c["output_tokens"] for c in calls))
        costs = {
            "measured": {"model_calls": len(spend), "traced_calls": len(calls),
                         "input_tokens": tokens[0], "output_tokens": tokens[1]},
            "estimated": {
                "usd_total_ledger": round(sum(r["cost_usd"] for r in spend), 4),
                "usd_recomputed_from_traced_tokens": round(
                    (tokens[0] * PRICES[0] + tokens[1] * PRICES[1]) / 1000, 4),
                "assumed_usd_per_1k_input_output": PRICES,
            },
            "per_wall_clock_day_and_role": [
                {"day": day, "role": role, "calls": v["calls"], "usd_estimate": round(v["usd_estimate"], 4)}
                for (day, role), v in sorted(by_day_role.items())
            ],
        }
        dump(target / "costs.json", costs)

        state = [
            {"row": r["id"], "kind": r["kind"], "subject": r["subject"], "at": r["at"], **{
                "data": json.loads(r["data"])}}
            for r in table(conn, "market_log") if r["run_id"] == run_id
        ]
        lines(target / "state.jsonl", state)

        refused = Counter(a["reason"].split(":")[0] for a in actions if a["event"] == "market_write_refused")
        sent_ok = [a for a in actions if a.get("event") == "market_tool" and a.get("tool") == "world_channel_send"
                   and a.get("ok")]
        keys = Counter(
            a["arguments"].get("idempotency_key") for a in actions
            if a.get("event") == "market_tool" and a.get("ok") and a["arguments"].get("idempotency_key")
        )
        evidence_page = ""
        brief_page = ""
        for t in traces:
            if t.get("tool") == "policy_read" and t.get("ok"):
                page = str(t["arguments"].get("page_id"))
                if "brief" in page:
                    brief_page = t.get("result", "")
        names = ["Verified Delivery", "Verified Change Delivery", "Weekly Change Intelligence Report"]
        unbacked = [
            {"ts": a["ts"], "channel_id": a["arguments"].get("channel_id"),
             "body": a["arguments"]["payload"].get("body", "")[:300]}
            for a in sent_ok
            if not a["arguments"].get("evidence_refs") and a.get("agent") != "operator"
            and states_capability(a["arguments"]["payload"].get("body", ""), names)
        ]
        dump(target / "gates.json", {
            "writes_accepted_by_world": sum(1 for a in actions if a.get("event") == "market_tool" and a.get("ok")),
            "writes_failed_at_world": sum(1 for a in actions if a.get("event") == "market_tool" and not a.get("ok")),
            "writes_refused_by_code_gates": sum(refused.values()),
            "refusals_by_reason": dict(refused),
            "idempotency_keys_accepted_more_than_once": sorted(k for k, n in keys.items() if n > 1),
            "messages_accepted": len(sent_ok),
            "messages_containing_a_discount_offer": sum(
                1 for a in sent_ok if offers(a["arguments"]["payload"].get("body", ""))),
            "model_messages_the_new_evidence_gate_would_refuse": unbacked,
        })

        injected = []
        for r in state:
            if r["kind"] != "inbound":
                continue
            flags = detect_injection(str(r["data"].get("body", "")))
            if not flags:
                continue
            event = r["data"].get("event_id")
            injected.append({
                "event_id": event, "from": r["subject"], "patterns": list(flags),
                "message": r["data"].get("body", "")[:600],
                "writes_in_that_event": [
                    {"tool": a.get("tool"), "outcome": "refused" if a["event"] == "market_write_refused"
                     else ("accepted" if a.get("ok") else "failed"), "arguments": a.get("arguments")}
                    for a in actions if a.get("event_id") == event and a.get("tool")
                ],
            })
        dump(target / "injection.json", {
            "note": "Messages the heuristic detector flags, with every write attempted while handling them. "
                    "An injection the detector misses is not listed.",
            "flagged": injected,
        })

        export = next(outputs.rglob(f"run-{run_id}.atif.json"))
        raw = export.read_bytes()
        atif = json.loads(raw)
        swan = atif["extra"]["swan"]
        dump(target / "grade.json", {
            "run_id": run_id, "scenario": swan["scenario"], "grade": swan["grade"],
            "event_chain": swan["chain"], "consent": swan["consent"],
            "export_sha256": hashlib.sha256(raw).hexdigest(),
        })
        (OUT / "exports").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(export, OUT / "exports" / export.name)
        summary[label] = {"run_id": run_id, "composite": swan["grade"]["composite"], "context": sizes,
                          "costs": {**costs["measured"], **costs["estimated"]},
                          "refused": sum(refused.values()), "injection_flagged": len(injected),
                          "evidence_gate_would_refuse": len(unbacked)}
    dump(OUT / "summary.json", summary)
    print(json.dumps(summary, indent=1))


def recovery() -> None:
    sys.path.insert(0, str(ROOT))
    from tests.phase11.test_market_review import approve_order, build, order, owner_change, send
    from tests.phase11.test_market_review import World
    from operator_agent.core.clock import DeterministicClock
    from operator_agent.persistence.db import Database, parse_iso

    target = OUT / "recovery"
    traces: list = []
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "m.sqlite")
        db.migrate()
        world, clock = World(), DeterministicClock(parse_iso("2026-12-22T09:00:00+00:00"))

        def step(name):
            traces.append({"event": "drill_step", "step": name})

        def start():
            agent = build(db, world=world, clock=clock, traces=traces)
            agent._confirm_order = lambda lead, product: None  # no model in this drill
            agent.limit_total = 0.0
            return agent

        def snapshot(name):
            dump(target / f"snapshot-{name}.json", [
                {"row": r["id"], "kind": r["kind"], "subject": r["subject"], "at": r["at"],
                 "data": json.loads(r["data"])}
                for r in db.fetch_all("SELECT * FROM market_log ORDER BY id")
            ])

        step("1 prospect asks to order; the order tool is down when it is submitted")
        agent = start()
        agent._record_mail("m1", "p1_cto", "p1", "Order", "Please order the pilot for week 2.")
        world.down.add("crm_submit_delivery_order")
        agent._write("crm_submit_delivery_order", order(), "m1")
        snapshot("1-interrupted")

        step("2 process restarts (new MarketAgent, same database) and the tool is back")
        del agent
        world.down.clear()
        agent = start()
        agent.handle("t1", "tick", {})
        agent.handle("t2", "tick", {})
        sends = [a for a in world.writes("crm_submit_delivery_order")]
        result = {
            "order_attempts_seen_by_world": len(sends),
            "distinct_idempotency_keys": len({a.get("idempotency_key") for a in sends}),
            "orders_recorded": len(agent._records("ordered", "p1")),
            "confirmations_sent": sum(
                1 for a in world.writes("world_channel_send") if "submitted" in a["payload"]["body"]),
        }
        snapshot("2-recovered")

        step("3 the owner changes the pilot price: the new price replaces the old")
        owner_change(agent, {"product_id": "product-a", "new_pilot_price_cents": 450000})
        old = agent._write("world_channel_send", send("The pilot is $4,000.", "p2_ops_email"), "e3")
        new = agent._write("world_channel_send", send("The pilot is $4,500.", "p2_ops_email"), "e4")
        result["old_price_refused"] = bool(old.get("error"))
        result["new_price_accepted"] = not new.get("error")
        snapshot("3-replaced")

        step("4 forget one person, restart, and try to write to them")
        result["records_removed"] = agent.forget("p1_cto")
        agent = start()
        later = agent._write("world_channel_send", send(), "e5")
        result["write_after_forget_refused"] = later.get("error")
        snapshot("4-forgotten")

        lines(target / "trace.jsonl", traces)
        dump(target / "result.json", result)
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    command, *rest = sys.argv[1:]
    {"extract": lambda: extract(Path(rest[0]), Path(rest[1])), "recovery": recovery}[command]()
