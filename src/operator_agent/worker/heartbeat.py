"""Heartbeat and scheduler: expiry, lease recovery and due-work enqueueing.

The heartbeat is deliberately model-free: it performs durable bookkeeping and
enqueues each due occurrence once using a durable slot key. Phase 3 adds
follow-up, stale-obligation, delivery-status-check and weekly-report jobs plus
stale spend-reservation cleanup.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any

from ..contracts.common import TraceKind
from ..persistence.db import iso, parse_iso

TERMINAL_OPPORTUNITY_STAGES = {
    "opted_out",
    "declined",
    "call_booked",
    "pilot_ordered",
    "pilot_signed",
    "handed_to_owner",
    "won",
    "lost",
}
TERMINAL_DELIVERY_STATUSES = {"delivered", "completed", "cancelled", "canceled", "rejected", "failed"}
ACTIVE_OPPORTUNITY_STAGES = {"new", "researching", "researched", "contacted", "replied", "qualified"}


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

    # ------------------------------------------------------------------ scheduler
    @staticmethod
    def _scheduler_flow_id(seed: str) -> str:
        return hashlib.sha256(f"operator-flow:{seed}".encode("utf-8")).hexdigest()[:32]

    def _slot_state(self, conn, job_key: str, due_at: str, now_iso: str, status: str) -> str:
        existing = conn.execute(
            "SELECT * FROM scheduler_slots WHERE job_key=?", (job_key,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO scheduler_slots(job_key, due_at, status, created_at, work_item_id) "
                "VALUES(?,?,?,?,NULL)",
                (job_key, due_at, status, now_iso),
            )
            return "new"
        if existing["status"] in {"deferred", "deferred_pending_approval"}:
            if existing["status"] == status:
                return "duplicate"
            conn.execute(
                "UPDATE scheduler_slots SET status=?, due_at=?, created_at=? WHERE job_key=?",
                (status, due_at, now_iso, job_key),
            )
            return "retry"
        return "duplicate"

    def _prospect_has_pending_approval(self, conn, prospect_id: str | None) -> bool:
        if not prospect_id:
            return False
        now_iso = iso(self._now())
        row = conn.execute(
            "SELECT 1 FROM approvals a JOIN outbox_actions o ON o.action_id = a.action_id "
            "WHERE a.status='pending' AND o.prospect_id=? AND o.status='pending_approval' "
            "AND (a.expires_at IS NULL OR a.expires_at > ?) LIMIT 1",
            (prospect_id, now_iso),
        ).fetchone()
        return row is not None

    def _opportunity_has_follow_up_work(self, conn, opp_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM work_items WHERE opportunity_id=? AND purpose='follow_up' "
            "AND status IN ('queued','processing') LIMIT 1",
            (opp_id,),
        ).fetchone()
        return row is not None

    def _opp_contact_id(self, conn, opp_row) -> str | None:
        contact_id = opp_row["contact_id"]
        if contact_id:
            return contact_id
        contact = conn.execute(
            "SELECT contact_id FROM contacts WHERE prospect_id=? ORDER BY contact_id LIMIT 1",
            (opp_row["prospect_id"],),
        ).fetchone()
        return contact["contact_id"] if contact else None

    def _enqueue_scheduled_work(
        self,
        conn,
        *,
        purpose: str,
        cause_key: str,
        job_key: str,
        due_at: str,
        prospect_id: str | None,
        opportunity_id: str | None,
        payload: dict[str, Any],
        trace_event: str,
        now_iso: str,
    ) -> str | None:
        work_item_id, created = self._enqueue_work(
            conn,
            purpose=purpose,
            cause_key=cause_key,
            prospect_id=prospect_id,
            opportunity_id=opportunity_id,
            payload=payload,
            created_at=now_iso,
        )
        conn.execute(
            "UPDATE scheduler_slots SET status='queued', work_item_id=?, due_at=? WHERE job_key=?",
            (work_item_id, due_at, job_key),
        )
        if created:
            self._trace(
                conn,
                TraceKind.HEARTBEAT,
                work_item_id=work_item_id,
                prospect_id=prospect_id,
                data={
                    "event": trace_event,
                    "job_key": job_key,
                    "due_slot": due_at,
                    "purpose": purpose,
                    "work_item_id": work_item_id,
                    "model_calls": 0,
                },
            )
            return work_item_id
        return None

    def _schedule_follow_ups(self, conn, now: datetime, now_iso: str, counts: dict[str, int]) -> None:
        limits = self._follow_up_limits()
        rows = conn.execute(
            "SELECT * FROM opportunities WHERE next_follow_up_at IS NOT NULL "
            "AND next_follow_up_at <= ? ORDER BY next_follow_up_at, rowid",
            (now_iso,),
        ).fetchall()
        for opp in rows:
            if opp["stage"] in TERMINAL_OPPORTUNITY_STAGES:
                continue
            contact_id = self._opp_contact_id(conn, opp)
            if not contact_id:
                continue
            try:
                fields = json.loads(opp["fields"] or "{}")
                follow_up_count = int(fields.get("follow_up_count", 0) or 0)
            except Exception:
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    prospect_id=opp["prospect_id"],
                    data={
                        "event": "scheduler_row_skipped",
                        "table": "opportunities",
                        "row_id": opp["opportunity_id"],
                        "reason": "malformed_fields",
                        "model_calls": 0,
                    },
                )
                continue
            if (
                follow_up_count >= int(limits["max_follow_ups"])
                or fields.get("cadence_exhausted")
                or self._is_suppressed(conn, contact_id)
                or self._on_hold(conn, contact_id)
            ):
                continue
            weekly_opens = self._follow_up_window_opens_at(
                conn, contact_id, now, limits=limits
            )
            span_opens = self._follow_up_span_opens_at(
                conn, contact_id, now, limits=limits
            )
            blocked_opens = [dt for dt in (weekly_opens, span_opens) if dt is not None]
            if blocked_opens:
                window_opens = max(blocked_opens)
                next_due = iso(window_opens)
                conn.execute(
                    "UPDATE opportunities SET next_follow_up_at=?, updated_at=? WHERE opportunity_id=?",
                    (next_due, now_iso, opp["opportunity_id"]),
                )
                weekly_binds = weekly_opens is not None and (
                    span_opens is None or weekly_opens >= span_opens
                )
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    prospect_id=opp["prospect_id"],
                    data={
                        "event": (
                            "follow_up_deferred_weekly_limit"
                            if weekly_binds
                            else "follow_up_deferred_span_limit"
                        ),
                        "opportunity_id": opp["opportunity_id"],
                        "contact_id": contact_id,
                        "next_follow_up_at": next_due,
                        "max_follow_ups": int(limits["max_follow_ups"]),
                        "max_follow_ups_per_week": int(limits["max_follow_ups_per_week"]),
                        "window_days": int(limits["window_days"]),
                        "span_days": int(limits["span_days"]),
                        "model_calls": 0,
                    },
                )
                continue
            due_slot = opp["next_follow_up_at"]
            job_key = f"follow_up:{opp['opportunity_id']}:{due_slot}"
            if self._opportunity_has_follow_up_work(conn, opp["opportunity_id"]):
                continue
            if self._prospect_has_pending_approval(conn, opp["prospect_id"]):
                state = self._slot_state(conn, job_key, due_slot, now_iso, "deferred_pending_approval")
                if state != "duplicate":
                    counts["deferred_jobs"] = counts.get("deferred_jobs", 0) + 1
                continue
            if self._slot_state(conn, job_key, due_slot, now_iso, "claimed") == "duplicate":
                continue
            flow_id = self._scheduler_flow_id(job_key)
            payload = {
                "prospect_id": opp["prospect_id"],
                "opportunity_id": opp["opportunity_id"],
                "contact_id": contact_id,
                "scheduled": True,
                "slot": due_slot,
                "scheduled_reason": "follow_up_due",
                "flow_trace_id": flow_id,
            }
            created = self._enqueue_scheduled_work(
                conn,
                purpose="follow_up",
                cause_key=f"scheduler:follow_up:{opp['opportunity_id']}:{due_slot}",
                job_key=job_key,
                due_at=due_slot,
                prospect_id=opp["prospect_id"],
                opportunity_id=opp["opportunity_id"],
                payload=payload,
                trace_event="follow_up_scheduled",
                now_iso=now_iso,
            )
            if created:
                counts["follow_ups"] = counts.get("follow_ups", 0) + 1

    def _schedule_stale_opportunities(self, conn, now: datetime, now_iso: str, counts: dict[str, int]) -> None:
        stale_hours = int(getattr(self.settings, "stale_opportunity_hours", 168))
        if stale_hours <= 0:
            return
        limits = self._follow_up_limits()
        cutoff = iso(now - timedelta(hours=stale_hours))
        rows = conn.execute(
            "SELECT o.* FROM opportunities o WHERE o.next_follow_up_at IS NULL "
            "AND o.updated_at <= ? AND EXISTS ("
            "SELECT 1 FROM commitments c WHERE c.prospect_id=o.prospect_id AND c.status='open'"
            ") ORDER BY o.updated_at, o.rowid",
            (cutoff,),
        ).fetchall()
        for opp in rows:
            if opp["stage"] in TERMINAL_OPPORTUNITY_STAGES:
                continue
            if opp["stage"] not in ACTIVE_OPPORTUNITY_STAGES:
                continue
            contact_id = self._opp_contact_id(conn, opp)
            if not contact_id:
                continue
            try:
                fields = json.loads(opp["fields"] or "{}")
                follow_up_count = int(fields.get("follow_up_count", 0) or 0)
            except Exception:
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    prospect_id=opp["prospect_id"],
                    data={
                        "event": "scheduler_row_skipped",
                        "table": "opportunities",
                        "row_id": opp["opportunity_id"],
                        "reason": "malformed_fields",
                        "model_calls": 0,
                    },
                )
                continue
            if (
                follow_up_count >= int(limits["max_follow_ups"])
                or fields.get("cadence_exhausted")
                or self._is_suppressed(conn, contact_id)
                or self._on_hold(conn, contact_id)
            ):
                continue
            if self._opportunity_has_follow_up_work(conn, opp["opportunity_id"]):
                continue
            weekly_opens = self._follow_up_window_opens_at(
                conn, contact_id, now, limits=limits
            )
            span_opens = self._follow_up_span_opens_at(
                conn, contact_id, now, limits=limits
            )
            blocked_opens = [dt for dt in (weekly_opens, span_opens) if dt is not None]
            if blocked_opens:
                window_opens = max(blocked_opens)
                next_due = iso(window_opens)
                conn.execute(
                    "UPDATE opportunities SET next_follow_up_at=?, updated_at=? WHERE opportunity_id=?",
                    (next_due, now_iso, opp["opportunity_id"]),
                )
                weekly_binds = weekly_opens is not None and (
                    span_opens is None or weekly_opens >= span_opens
                )
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    prospect_id=opp["prospect_id"],
                    data={
                        "event": (
                            "stale_follow_up_deferred_weekly_limit"
                            if weekly_binds
                            else "stale_follow_up_deferred_span_limit"
                        ),
                        "opportunity_id": opp["opportunity_id"],
                        "contact_id": contact_id,
                        "next_follow_up_at": next_due,
                        "max_follow_ups": int(limits["max_follow_ups"]),
                        "max_follow_ups_per_week": int(limits["max_follow_ups_per_week"]),
                        "window_days": int(limits["window_days"]),
                        "span_days": int(limits["span_days"]),
                        "model_calls": 0,
                    },
                )
                continue
            try:
                updated = parse_iso(opp["updated_at"])
                due_at = iso(updated + timedelta(hours=stale_hours)) if updated else now_iso
            except Exception:
                due_at = now_iso
            job_key = f"stale_opportunity:{opp['opportunity_id']}:{due_at}"
            if self._prospect_has_pending_approval(conn, opp["prospect_id"]):
                state = self._slot_state(conn, job_key, due_at, now_iso, "deferred_pending_approval")
                if state != "duplicate":
                    counts["deferred_jobs"] = counts.get("deferred_jobs", 0) + 1
                continue
            if self._slot_state(conn, job_key, due_at, now_iso, "claimed") == "duplicate":
                continue
            flow_id = self._scheduler_flow_id(job_key)
            payload = {
                "prospect_id": opp["prospect_id"],
                "opportunity_id": opp["opportunity_id"],
                "contact_id": contact_id,
                "scheduled": True,
                "slot": due_at,
                "stale": True,
                "scheduled_reason": "stale_open_obligation",
                "flow_trace_id": flow_id,
            }
            created = self._enqueue_scheduled_work(
                conn,
                purpose="follow_up",
                cause_key=f"scheduler:stale_follow_up:{opp['opportunity_id']}:{due_at}",
                job_key=job_key,
                due_at=due_at,
                prospect_id=opp["prospect_id"],
                opportunity_id=opp["opportunity_id"],
                payload=payload,
                trace_event="stale_opportunity_scheduled",
                now_iso=now_iso,
            )
            if created:
                counts["stale_opportunities"] = counts.get("stale_opportunities", 0) + 1

    def _schedule_weekly_reports(self, conn, now: datetime, now_iso: str, counts: dict[str, int]) -> None:
        interval_days = int(getattr(self.settings, "weekly_report_interval_days", 7))
        if interval_days <= 0:
            return
        goal = conn.execute(
            "SELECT * FROM goals WHERE active=1 ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if goal is None or not goal["window_start"]:
            return
        try:
            start = parse_iso(goal["window_start"])
            window_end = parse_iso(goal["window_end"]) if goal["window_end"] else None
        except Exception:
            return
        if start is None:
            return
        interval = timedelta(days=interval_days)
        period = 1
        while period <= 520:
            due_at = iso(start + interval * period)
            due_dt = parse_iso(due_at)
            if due_dt > now:
                break
            if window_end is not None and due_dt > window_end:
                break
            job_key = f"weekly_report:{goal['goal_id']}:{due_at}"
            if self._slot_state(conn, job_key, due_at, now_iso, "claimed") != "duplicate":
                flow_id = self._scheduler_flow_id(job_key)
                payload = {
                    "scheduled": True,
                    "slot": due_at,
                    "period": period,
                    "goal_id": goal["goal_id"],
                    "scheduled_reason": "weekly_report",
                    "flow_trace_id": flow_id,
                }
                created = self._enqueue_scheduled_work(
                    conn,
                    purpose="weekly_report",
                    cause_key=f"scheduler:weekly_report:{goal['goal_id']}:{due_at}",
                    job_key=job_key,
                    due_at=due_at,
                    prospect_id=None,
                    opportunity_id=None,
                    payload=payload,
                    trace_event="weekly_report_scheduled",
                    now_iso=now_iso,
                )
                if created:
                    counts["weekly_reports"] = counts.get("weekly_reports", 0) + 1
            period += 1

    def _claim_delivery_status_checks(self, conn, now: datetime, now_iso: str) -> list[dict[str, Any]]:
        interval_hours = int(getattr(self.settings, "delivery_status_check_interval_hours", 24))
        if interval_hours <= 0:
            return []
        interval = timedelta(hours=interval_hours)
        rows = conn.execute(
            "SELECT * FROM delivery_orders ORDER BY updated_at, rowid"
        ).fetchall()
        claims: list[dict[str, Any]] = []
        for order in rows:
            if order["status"] in TERMINAL_DELIVERY_STATUSES:
                continue
            try:
                updated = parse_iso(order["updated_at"])
                if updated is None:
                    continue
                due_at = iso(updated + interval)
                if parse_iso(due_at) > now:
                    continue
            except Exception:
                continue
            job_key = f"delivery_status_check:{order['order_id']}:{due_at}"
            existing = conn.execute(
                "SELECT * FROM scheduler_slots WHERE job_key=?", (job_key,)
            ).fetchone()
            if existing is not None and existing["status"] == "checking":
                try:
                    created_at = parse_iso(existing["created_at"])
                except Exception:
                    created_at = None
                stale = created_at is None or created_at <= now - timedelta(
                    seconds=max(1, int(self.settings.lease_ttl_seconds))
                )
                if stale:
                    conn.execute(
                        "UPDATE scheduler_slots SET status='deferred' WHERE job_key=?", (job_key,)
                    )
            if self._slot_state(conn, job_key, due_at, now_iso, "checking") == "duplicate":
                continue
            claims.append({"order": dict(order), "job_key": job_key, "due_at": due_at})
        return claims

    def _process_delivery_status_claims(self, claims: list[dict[str, Any]], counts: dict[str, int]) -> None:
        for index, claim in enumerate(claims):
            order = claim["order"]
            order_id = order["order_id"]
            job_key = claim["job_key"]
            if self.is_stopped():
                with self.db.transaction() as conn:
                    for remaining in claims[index:]:
                        conn.execute(
                            "UPDATE scheduler_slots SET status='deferred' WHERE job_key=?",
                            (remaining["job_key"],),
                        )
                counts["deferred_jobs"] = counts.get("deferred_jobs", 0) + (len(claims) - index)
                break
            try:
                request_payload = self._safe_json(order.get("request")) if order.get("request") else {}
                requested_channel = (
                    request_payload.get("delivery_channel")
                    if isinstance(request_payload, dict)
                    else None
                )
                status_result = self._delivery_order_status(
                    order_id=order_id,
                    product_id=order.get("product_id"),
                    requested_channel=requested_channel,
                    strict=False,
                )
            except Exception as exc:  # noqa: BLE001 - outage leaves the slot retryable
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE scheduler_slots SET status='deferred' WHERE job_key=?", (job_key,)
                    )
                    self._trace(
                        conn,
                        TraceKind.HEARTBEAT,
                        prospect_id=order.get("prospect_id"),
                        data={
                            "event": "delivery_status_check",
                            "order_id": order_id,
                            "job_key": job_key,
                            "result": "deferred",
                            "error_type": type(exc).__name__,
                            "model_calls": 0,
                        },
                    )
                counts["deferred_jobs"] = counts.get("deferred_jobs", 0) + 1
                continue
            now_iso = self._now_iso()
            with self.db.transaction() as conn:
                if self._control(conn)["stopped"]:
                    deferred = claims[index:]
                    for remaining in deferred:
                        conn.execute(
                            "UPDATE scheduler_slots SET status='deferred' WHERE job_key=?",
                            (remaining["job_key"],),
                        )
                    counts["deferred_jobs"] = counts.get("deferred_jobs", 0) + len(deferred)
                    break
                conn.execute(
                    "UPDATE scheduler_slots SET status='checked' WHERE job_key=?", (job_key,)
                )
                counts["delivery_status_checks"] = counts.get("delivery_status_checks", 0) + 1
                if status_result is None:
                    conn.execute(
                        "UPDATE delivery_orders SET updated_at=? WHERE order_id=?",
                        (now_iso, order_id),
                    )
                    self._trace(
                        conn,
                        TraceKind.HEARTBEAT,
                        prospect_id=order.get("prospect_id"),
                        data={
                            "event": "delivery_status_check",
                            "order_id": order_id,
                            "job_key": job_key,
                            "result": "not_found",
                            "model_calls": 0,
                        },
                    )
                    continue
                new_status = str(status_result.status)
                previous_status = order["status"]
                changed = new_status != previous_status
                conn.execute(
                    "UPDATE delivery_orders SET status=?, response=?, updated_at=? WHERE order_id=?",
                    (
                        new_status,
                        json.dumps(
                            {
                                "order_id": order_id,
                                "status": new_status,
                                "detail": getattr(status_result, "detail", None),
                                "reviewer": getattr(status_result, "reviewer", None),
                            },
                            sort_keys=True,
                        ),
                        now_iso,
                        order_id,
                    ),
                )
                opp = None
                if order.get("opportunity_id"):
                    opp = conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id=?",
                        (order["opportunity_id"],),
                    ).fetchone()
                if opp is not None and changed:
                    try:
                        fields = json.loads(opp["fields"] or "{}")
                        if not isinstance(fields, dict):
                            fields = {}
                    except Exception:
                        fields = {}
                    fields["last_order_status"] = new_status
                    self._update_opportunity(
                        conn, opp["opportunity_id"], fields=fields
                    )
                work_item_id = None
                if changed:
                    contact_id = None
                    if opp is not None:
                        contact_id = self._opp_contact_id(conn, opp)
                    if not contact_id:
                        pilot_row = conn.execute(
                            "SELECT signed_by FROM pilots WHERE prospect_id=? ORDER BY created_at DESC LIMIT 1",
                            (order.get("prospect_id"),),
                        ).fetchone()
                        if pilot_row is not None:
                            contact_id = pilot_row["signed_by"]
                    if not contact_id and order.get("prospect_id"):
                        c_row = conn.execute(
                            "SELECT contact_id FROM contacts WHERE prospect_id=? ORDER BY contact_id LIMIT 1",
                            (order["prospect_id"],),
                        ).fetchone()
                        if c_row is not None:
                            contact_id = c_row["contact_id"]
                    if contact_id:
                        flow_seed = f"delivery_status:{order_id}:{new_status}"
                        flow_id = self._scheduler_flow_id(flow_seed)
                        work_item_id, created = self._enqueue_work(
                            conn,
                            purpose="pilot_status_update",
                            cause_key=f"scheduler:pilot_status:{order_id}:{new_status}:{claim['due_at']}",
                            prospect_id=order.get("prospect_id"),
                            opportunity_id=order.get("opportunity_id"),
                            payload={
                                "order_id": order_id,
                                "prospect_id": order.get("prospect_id"),
                                "contact_id": contact_id,
                                "opportunity_id": order.get("opportunity_id"),
                                "product_id": order.get("product_id"),
                                "scheduled": True,
                                "slot": claim["due_at"],
                                "scheduled_reason": "delivery_status_changed",
                                "latest_event": {
                                    "event_id": f"delivery-check:{order_id}:{new_status}",
                                    "text": f"Delivery status changed to {new_status}.",
                                    "subject": f"Order {order_id} status: {new_status}",
                                    "metadata": {
                                        "order_id": order_id,
                                        "status": new_status,
                                        "previous_status": previous_status,
                                    },
                                    "type": "pilot_status_changed",
                                },
                                "flow_trace_id": flow_id,
                            },
                            created_at=now_iso,
                        )
                        if created:
                            counts["status_updates"] = counts.get("status_updates", 0) + 1
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    work_item_id=work_item_id,
                    prospect_id=order.get("prospect_id"),
                    data={
                        "event": "delivery_status_check",
                        "order_id": order_id,
                        "job_key": job_key,
                        "result": "changed" if changed else "unchanged",
                        "previous_status": previous_status,
                        "status": new_status,
                        "status_update_work_item_id": work_item_id,
                        "model_calls": 0,
                    },
                )

    def _scheduler_tick(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        claims: list[dict[str, Any]] = []
        now = self._now()
        now_iso = iso(now)
        with self.db.transaction() as conn:
            if self._control(conn)["stopped"]:
                return {"stopped": 1}
            self._schedule_follow_ups(conn, now, now_iso, counts)
            self._schedule_stale_opportunities(conn, now, now_iso, counts)
            self._schedule_weekly_reports(conn, now, now_iso, counts)
            deferred_rows = conn.execute(
                "SELECT work_item_id, failure_cause, next_retry_at FROM work_items WHERE status='deferred' "
                "ORDER BY updated_at, rowid"
            ).fetchall()
            try:
                owner_version = self.registry.owner().version
            except Exception:
                owner_version = None
            day = self._now().date().isoformat()
            try:
                if hasattr(self, "_wall_now"):
                    wall_now = float(self._wall_now())
                else:
                    import time as _time

                    wall_now = float(_time.time())
            except Exception:
                import time as _time

                wall_now = float(_time.time())
            requeue_rows = []
            for row in deferred_rows:
                cause = row["failure_cause"] or ""
                if (
                    cause.startswith("spend:")
                    and owner_version
                    and f":owner={owner_version}:" in cause
                    and f":day={day}" in cause
                ):
                    # Still under the same owner spend limits: avoid a defer/requeue
                    # churn loop until limits or the accounting day change.
                    continue
                next_retry_at = row["next_retry_at"] if "next_retry_at" in row.keys() else None
                if next_retry_at:
                    try:
                        retry_dt = parse_iso(next_retry_at)
                    except Exception:
                        retry_dt = None
                    if retry_dt is not None and retry_dt.timestamp() > wall_now:
                        # Deferred model failure: real wall time has not reached
                        # its next retry slot yet.
                        continue
                requeue_rows.append(row)
            if requeue_rows:
                for row in requeue_rows:
                    conn.execute(
                        "UPDATE work_items SET status='queued', next_retry_at=NULL, updated_at=? "
                        "WHERE work_item_id=? AND status='deferred'",
                        (now_iso, row["work_item_id"]),
                    )
                counts["requeued_deferred"] = len(requeue_rows)
                self._trace(
                    conn,
                    TraceKind.HEARTBEAT,
                    data={
                        "event": "deferred_work_requeued",
                        "work_item_ids": [row["work_item_id"] for row in requeue_rows[:50]],
                        "count": len(requeue_rows),
                        "model_calls": 0,
                    },
                )
            claims = self._claim_delivery_status_checks(conn, now, now_iso)
        if claims:
            self._process_delivery_status_claims(claims, counts)
        return counts

    def _release_stale_spend_reservations(self) -> int:
        import time as _time

        now = self._now()
        wall_now = _time.time()
        ttl = max(1, int(self.settings.lease_ttl_seconds))
        threshold = now - timedelta(seconds=ttl)
        released = 0
        with self.db.transaction() as conn:
            if self._control(conn)["stopped"]:
                return 0
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS spend_reservation_wall("
                    "reservation_id TEXT PRIMARY KEY, wall_reserved_at REAL NOT NULL, run_id TEXT)"
                )
                wall_rows = {
                    row["reservation_id"]: dict(row)
                    for row in conn.execute("SELECT * FROM spend_reservation_wall").fetchall()
                }
            except Exception:
                wall_rows = {}
            rows = conn.execute(
                "SELECT * FROM spend_reservations WHERE status='held' ORDER BY reserved_at, rowid"
            ).fetchall()
            for row in rows:
                meta = wall_rows.get(row["reservation_id"])
                stale = False
                if meta is not None:
                    run_id = meta.get("run_id")
                    if run_id:
                        run_row = conn.execute(
                            "SELECT status FROM runs WHERE run_id=?", (run_id,)
                        ).fetchone()
                        if run_row is not None and run_row["status"] == "running":
                            lease_row = conn.execute(
                                "SELECT status, expires_at FROM leases WHERE run_id=?", (run_id,)
                            ).fetchone()
                            if (
                                lease_row is not None
                                and lease_row["status"] == "active"
                                and parse_iso(lease_row["expires_at"]) > now
                            ):
                                continue
                    try:
                        reserved_at = parse_iso(row["reserved_at"])
                    except Exception:
                        reserved_at = None
                    stale = (
                        wall_now - float(meta.get("wall_reserved_at") or wall_now) >= ttl
                        or (reserved_at is not None and reserved_at <= threshold)
                    )
                else:
                    running = conn.execute(
                        "SELECT COUNT(*) AS c FROM runs WHERE status='running'"
                    ).fetchone()["c"]
                    if int(running or 0) > 0:
                        continue
                    try:
                        reserved_at = parse_iso(row["reserved_at"])
                    except Exception:
                        reserved_at = None
                    stale = reserved_at is not None and reserved_at <= threshold
                if not stale:
                    continue
                cursor = conn.execute(
                    "UPDATE spend_reservations SET status='released', actual_usd=0.0, "
                    "settlement_note='stale_reservation_recovered' "
                    "WHERE reservation_id=? AND status='held'",
                    (row["reservation_id"],),
                )
                if cursor.rowcount and cursor.rowcount > 0:
                    released += 1
                    self._trace(
                        conn,
                        TraceKind.SPEND,
                        agent_id=row["agent_id"],
                        data={
                            "event": "stale_reservation_released",
                            "reservation_id": row["reservation_id"],
                            "agent_id": row["agent_id"],
                            "reserved_at": row["reserved_at"],
                            "model_calls": 0,
                        },
                    )
        return released

    def _retry_pending_redaction_jobs(self) -> int:
        try:
            rows = self.db.fetch_all(
                "SELECT command_id FROM redaction_jobs WHERE status='pending' "
                "ORDER BY updated_at, rowid LIMIT 25"
            )
        except Exception:
            return 0
        completed = 0
        for row in rows:
            try:
                result = self._run_forget_scrub(row["command_id"])
                if result.get("scrub_status") == "complete":
                    completed += 1
            except Exception:
                continue
        return completed

    # ------------------------------------------------------------------ tick
    def heartbeat_tick(self) -> dict[str, Any]:
        """Heartbeat: expiry, lease recovery and due-job scheduling with zero model calls."""
        if self.is_stopped():
            self._trace_now(
                TraceKind.HEARTBEAT,
                data={"event": "heartbeat_skipped_stopped", "stopped": True, "model_calls": 0},
            )
            return {
                "expired_approvals": 0,
                "expired_leases": 0,
                "fenced_runs": 0,
                "requeued_work_items": 0,
                "model_calls": 0,
                "stopped": True,
            }
        sync_clock = getattr(self.services, "sync_clock", None)
        if callable(sync_clock):
            try:
                sync_clock()
            except Exception:
                # Keep the last synchronised market time; local audit remains
                # authoritative and the next tick retries the clock mapping.
                pass
        expired_approvals = self.expire_approvals()
        recovery = self.recover_expired_leases()
        scheduled = self._scheduler_tick()
        released = self._release_stale_spend_reservations()
        retried_redactions = self._retry_pending_redaction_jobs()
        result: dict[str, Any] = {
            "expired_approvals": expired_approvals,
            "expired_leases": recovery["expired_leases"],
            "fenced_runs": recovery["fenced_runs"],
            "requeued_work_items": recovery["requeued_work_items"],
            "model_calls": 0,
        }
        if "stopped" in scheduled:
            result["stopped"] = True
        for key in (
            "follow_ups",
            "stale_opportunities",
            "weekly_reports",
            "delivery_status_checks",
            "status_updates",
            "deferred_jobs",
            "requeued_deferred",
            "released_spend_reservations",
            "redaction_jobs_retried",
        ):
            value = scheduled.get(key, 0)
            if key == "released_spend_reservations":
                value = released
            if key == "redaction_jobs_retried":
                value = retried_redactions
            if value:
                result[key] = value
        return result
