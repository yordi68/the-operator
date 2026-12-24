"""Phase 1 heartbeat hooks: approval expiry, lease recovery and an idle tick.

The heartbeat is deliberately model-free: it only performs durable bookkeeping
in SQLite. Phase 3 adds scheduling/follow-up jobs on top of this mixin.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ..contracts.common import TraceKind
from ..persistence.db import iso, parse_iso


class HeartbeatMixin:
    # ------------------------------------------------------------------ approvals
    def expire_approvals(self) -> int:
        """Expire pending approvals past ``expires_at`` and their pending actions.

        Returns the number of approvals transitioned. Idempotent: a second call
        with the same clock finds no pending expired approvals and returns 0.
        All updates happen in one transaction with a trace per approval.
        """
        now = self.clock.now()
        now_iso = iso(now)
        expired = 0
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT ap.*, o.prospect_id AS action_prospect_id "
                "FROM approvals ap LEFT JOIN outbox_actions o ON o.action_id = ap.action_id "
                "WHERE ap.status = 'pending' AND ap.expires_at IS NOT NULL "
                "ORDER BY ap.requested_at, ap.rowid"
            ).fetchall()
            for row in rows:
                approval = dict(row)
                try:
                    expires_at = parse_iso(approval["expires_at"])
                except (TypeError, ValueError):
                    continue
                if expires_at is None or expires_at > now:
                    continue
                conn.execute(
                    "UPDATE approvals SET status='expired', reason='expired' "
                    "WHERE approval_id=? AND status='pending'",
                    (approval["approval_id"],),
                )
                action_cursor = conn.execute(
                    "UPDATE outbox_actions SET status='expired', held_reason='approval_expired', updated_at=? "
                    "WHERE action_id=? AND status='pending_approval'",
                    (now_iso, approval["action_id"]),
                )
                expired += 1
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    action_id=approval["action_id"],
                    prospect_id=approval.get("action_prospect_id"),
                    data={
                        "event": "approval_expired",
                        "approval_id": approval["approval_id"],
                        "action_id": approval["action_id"],
                        "expires_at": approval["expires_at"],
                        "action_expired": bool(action_cursor.rowcount and action_cursor.rowcount > 0),
                        "model_calls": 0,
                    },
                )
        return expired

    # ------------------------------------------------------------------ leases
    def _recover_expired_leases_in_tx(self, conn, now: datetime, now_iso: str) -> dict[str, int]:
        """Fence expired active leases, their running runs and processing work.

        Must be called inside an existing transaction. Only ``processing`` work
        items belonging to the expired lease's runs are requeued; a later
        ``process_next`` resumes from the work item's existing checkpoint.
        """
        counts = {"expired_leases": 0, "fenced_runs": 0, "requeued_work_items": 0}
        rows = conn.execute(
            "SELECT * FROM leases WHERE status='active' AND expires_at IS NOT NULL "
            "ORDER BY acquired_at, rowid"
        ).fetchall()
        for lease_row in rows:
            lease = dict(lease_row)
            try:
                expires_at = parse_iso(lease["expires_at"])
            except (TypeError, ValueError):
                continue
            if expires_at is None or expires_at > now:
                continue
            lease_id = lease["lease_id"]
            conn.execute(
                "UPDATE leases SET status='expired' WHERE lease_id=? AND status='active'",
                (lease_id,),
            )
            lease_run_id = lease.get("run_id")
            if lease_run_id:
                run_rows = conn.execute(
                    "SELECT * FROM runs WHERE lease_id=? OR run_id=?", (lease_id, lease_run_id)
                ).fetchall()
            else:
                run_rows = conn.execute("SELECT * FROM runs WHERE lease_id=?", (lease_id,)).fetchall()
            work_item_ids: list[str] = []
            fenced_run_ids: list[str] = []
            for run_row in run_rows:
                run = dict(run_row)
                work_item_id = run.get("work_item_id")
                if work_item_id and work_item_id not in work_item_ids:
                    work_item_ids.append(work_item_id)
                if run["status"] == "running":
                    cursor = conn.execute(
                        "UPDATE runs SET status='fenced', returned_at=? WHERE run_id=? AND status='running'",
                        (now_iso, run["run_id"]),
                    )
                    if cursor.rowcount and cursor.rowcount > 0:
                        counts["fenced_runs"] += 1
                        fenced_run_ids.append(run["run_id"])
            requeued_ids: list[str] = []
            for work_item_id in work_item_ids:
                cursor = conn.execute(
                    "UPDATE work_items SET status='queued', updated_at=? "
                    "WHERE work_item_id=? AND status='processing'",
                    (now_iso, work_item_id),
                )
                if cursor.rowcount and cursor.rowcount > 0:
                    requeued_ids.append(work_item_id)
                    counts["requeued_work_items"] += 1
            counts["expired_leases"] += 1
            self._trace(
                conn,
                TraceKind.HEARTBEAT,
                work_item_id=requeued_ids[0] if requeued_ids else None,
                prospect_id=lease.get("prospect_id"),
                data={
                    "event": "lease_expired",
                    "lease_id": lease_id,
                    "prospect_id": lease.get("prospect_id"),
                    "run_id": lease_run_id,
                    "expires_at": lease["expires_at"],
                    "fenced_run_ids": fenced_run_ids,
                    "requeued_work_item_ids": requeued_ids,
                    "model_calls": 0,
                },
            )
        return counts

    def recover_expired_leases(self) -> dict[str, int]:
        """Recover all active leases whose deadline has passed."""
        now = self.clock.now()
        now_iso = iso(now)
        with self.db.transaction() as conn:
            return self._recover_expired_leases_in_tx(conn, now, now_iso)

    # ------------------------------------------------------------------ tick
    def heartbeat_tick(self) -> dict[str, Any]:
        """Minimal Phase 1 heartbeat: expiry + lease recovery, zero model calls."""
        expired_approvals = self.expire_approvals()
        recovery = self.recover_expired_leases()
        return {
            "expired_approvals": expired_approvals,
            "expired_leases": recovery["expired_leases"],
            "fenced_runs": recovery["fenced_runs"],
            "requeued_work_items": recovery["requeued_work_items"],
            "model_calls": 0,
        }
