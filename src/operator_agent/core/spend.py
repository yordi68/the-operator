"""Spend ledger: reserve before model calls and settle from recorded usage."""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from ..contracts.registry import SpendLimits
from ..model.scripted import INPUT_USD_PER_1K, OUTPUT_USD_PER_1K
from ..persistence.db import Database, iso


class SpendLimitExceeded(RuntimeError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class SpendLedger:
    def __init__(
        self,
        db: Database,
        clock,
        *,
        limits: SpendLimits | None = None,
        input_usd_per_1k: float = INPUT_USD_PER_1K,
        output_usd_per_1k: float = OUTPUT_USD_PER_1K,
    ) -> None:
        self.db = db
        self.clock = clock
        self.limits = limits or SpendLimits(total_usd=5.0, daily_usd=0.5, per_agent_daily_usd=0.25)
        self.input_usd_per_1k = input_usd_per_1k
        self.output_usd_per_1k = output_usd_per_1k

    def estimate_cost_usd(self, input_tokens: int, max_output_tokens: int | None) -> float:
        if max_output_tokens is None or max_output_tokens <= 0:
            raise SpendLimitExceeded("unbounded_cost", "max output tokens must be bounded to reserve spend")
        if input_tokens < 0:
            raise SpendLimitExceeded("invalid_estimate", "input tokens must be non-negative")
        return round(
            input_tokens / 1000.0 * self.input_usd_per_1k
            + max_output_tokens / 1000.0 * self.output_usd_per_1k,
            6,
        )

    def reserve(
        self,
        *,
        agent_id: str,
        input_tokens: int,
        max_output_tokens: int | None,
        model: str,
        limits: SpendLimits | None = None,
        agent_daily_limit_usd: float | None = None,
        run_id: str | None = None,
    ) -> str:
        limits = limits or self.limits
        amount = self.estimate_cost_usd(input_tokens, max_output_tokens)
        now = self.clock.now()
        day = now.date().isoformat() if isinstance(now, datetime) else str(now)[:10]
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT agent_id, day, amount_usd, actual_usd, status FROM spend_reservations "
                "WHERE status IN ('held','settled')"
            ).fetchall()
            total_used = 0.0
            daily_used = 0.0
            agent_day_used = 0.0
            for row in rows:
                used = float(row["actual_usd"] if row["status"] == "settled" else row["amount_usd"])
                total_used += used
                if row["day"] == day:
                    daily_used += used
                    if row["agent_id"] == agent_id:
                        agent_day_used += used
            if total_used + amount > limits.total_usd + 1e-9:
                raise SpendLimitExceeded("total_limit", f"would exceed owner total limit {limits.total_usd}")
            if daily_used + amount > limits.daily_usd + 1e-9:
                raise SpendLimitExceeded("daily_limit", f"would exceed owner daily limit {limits.daily_usd}")
            agent_limit = limits.per_agent_daily_usd
            if agent_daily_limit_usd is not None:
                agent_limit = min(agent_limit, agent_daily_limit_usd)
            if agent_day_used + amount > agent_limit + 1e-9:
                raise SpendLimitExceeded("per_agent_daily_limit", f"would exceed agent limit {agent_limit}")
            reservation_id = f"res-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO spend_reservations(reservation_id, agent_id, day, amount_usd, reserved_at, status, model) "
                "VALUES(?,?,?,?,?,?,?)",
                (reservation_id, agent_id, day, amount, iso(now), "held", model),
            )
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS spend_reservation_wall("
                    "reservation_id TEXT PRIMARY KEY, wall_reserved_at REAL NOT NULL, run_id TEXT)"
                )
                conn.execute(
                    "INSERT OR REPLACE INTO spend_reservation_wall(reservation_id, wall_reserved_at, run_id) "
                    "VALUES(?,?,?)",
                    (reservation_id, time.time(), run_id),
                )
            except Exception:
                pass
            return reservation_id

    def settle(
        self,
        reservation_id: str,
        *,
        actual_usd: float,
        input_tokens: int,
        output_tokens: int,
        model: str,
    ) -> float:
        now = self.clock.now()
        day = now.date().isoformat() if isinstance(now, datetime) else str(now)[:10]
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM spend_reservations WHERE reservation_id=?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise SpendLimitExceeded("unknown_reservation", reservation_id)
            if row["status"] not in {"held", "released"}:
                raise SpendLimitExceeded("reservation_not_held", f"reservation is {row['status']}")
            if row["status"] == "released" and row["settlement_note"] != "stale_reservation_recovered":
                raise SpendLimitExceeded("reservation_not_held", f"reservation is {row['status']}")
            actual = round(float(actual_usd), 6)
            ledger_day = row["day"] or day
            conn.execute(
                "UPDATE spend_reservations SET status='settled', actual_usd=?, input_tokens=?, output_tokens=?, "
                "model=?, settlement_note='settled_from_usage' WHERE reservation_id=?",
                (actual, input_tokens, output_tokens, model, reservation_id),
            )
            conn.execute(
                "INSERT INTO spend_ledger(reservation_id, agent_id, day, model, input_tokens, output_tokens, cost_usd, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (reservation_id, row["agent_id"], ledger_day, model, input_tokens, output_tokens, actual, iso(now)),
            )
            return actual

    def release(self, reservation_id: str, note: str = "released_on_failure") -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE spend_reservations SET status='released', actual_usd=0.0, settlement_note=? "
                "WHERE reservation_id=? AND status='held'",
                (note, reservation_id),
            )

    def totals_by_day_and_agent(self) -> list[dict]:
        rows = self.db.fetch_all(
            "SELECT day, agent_id, COALESCE(SUM(cost_usd),0) AS cost_usd, "
            "COALESCE(SUM(input_tokens),0) AS input_tokens, COALESCE(SUM(output_tokens),0) AS output_tokens, COUNT(*) AS calls "
            "FROM spend_ledger GROUP BY day, agent_id ORDER BY day, agent_id"
        )
        return [dict(r) for r in rows]

    def total_spent(self) -> float:
        row = self.db.fetch_one("SELECT COALESCE(SUM(cost_usd),0) AS c FROM spend_ledger")
        return float(row["c"] if row else 0.0)
