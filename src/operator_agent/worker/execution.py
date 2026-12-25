"""Execution mixin: leases, model invocation, context gathering, reporting and forecasts."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from pydantic import ValidationError
from ..context.assembler import ContextAssembler, ContextBudgetExceeded, RequiredContextMissing
from ..contracts.actions import Proposal
from ..contracts.common import (
    ActionType,
    InboundEventType,
    OwnerCommandType,
    PolicyTier,
    ProposalKind,
    ProposalStatus,
    TraceKind,
    WorkStatus,
)
from ..contracts.model import ModelTask
from ..contracts.registry import InstructionTemplate, OwnerEntry, OwnerGoal, OwnerRule, SpendLimits
from ..core.memory_ops import active_facts, forget_in_transaction, new_id as mem_new_id, remember, scrub_files
from ..core.spend import SpendLedger, SpendLimitExceeded
from ..model.approved import (
    ModelProviderError,
    PERMANENT,
    PROVIDER_BLOCKED,
    TRANSIENT,
)
from ..persistence.db import Database, iso, parse_iso
from ..registries.store import ID_FIELD, RegistryStore, RegistryValidationError, next_version, validate_entry
from ..runtime.deep_agents_runtime import (
    FRAMEWORK_ENTRYPOINT,
    FRAMEWORK_NAME,
    GRAPH_RUNTIME,
    DeepAgentsRuntime,
    RuntimeInvocation,
    RuntimeResult,
    checkpoint_path_for,
)
from ..runtime.scripted_chat import PromptBudgetExceeded
from ..runtime.tools import scratch_tool_schemas

from .common import (
    FencedRun,
    MODEL_PROVIDER_BLOCKED_RETRY_SECONDS,
    MODEL_RETRY_DELAY_SECONDS,
    PROPOSAL_KINDS_WITH_CONTACT,
    REJECTED_REPLY_MAX_RETRIES,
    REJECTED_REPLY_TERMINAL_REASONS,
    TOOL_KIND_KEYWORDS,
    WorkDeferred,
    WorkItemInvalid,
)


class ExecutionMixin:
    def _save_checkpoint(
        self,
        work_item_id: str,
        state: dict[str, Any],
        *,
        thread_id: str | None = None,
        run: dict[str, Any] | None = None,
    ) -> int:
        thread_id = thread_id or f"work:{work_item_id}"
        with self._write_tx() as conn:
            ctrl = self._control(conn)
            if ctrl["stopped"]:
                raise FencedRun("stopped")
            if run is not None:
                current_run = conn.execute(
                    "SELECT status FROM runs WHERE run_id=?", (run["run_id"],)
                ).fetchone()
                lease_row = conn.execute(
                    "SELECT status, expires_at FROM leases WHERE lease_id=?", (run["lease_id"],)
                ).fetchone()
                if (
                    current_run is None
                    or current_run["status"] != "running"
                    or lease_row is None
                    or lease_row["status"] != "active"
                    or parse_iso(lease_row["expires_at"]) <= self._now()
                ):
                    raise FencedRun("stale_lease")
                if int(ctrl["control_version"]) != int(run["control_version"]):
                    raise FencedRun("control_version_changed")
            if (
                state.get("control_version") is not None
                and int(ctrl["control_version"]) != int(state["control_version"])
            ):
                raise FencedRun("control_version_changed")
            row = conn.execute(
                "SELECT COALESCE(MAX(step), 0) AS s FROM checkpoints WHERE thread_id=?", (thread_id,)
            ).fetchone()
            step = int(row["s"] or 0) + 1
            conn.execute(
                "INSERT INTO checkpoints(thread_id, step, state, updated_at, work_item_id, redacted) VALUES(?,?,?,?,?,0)",
                (thread_id, step, json.dumps(state, sort_keys=True, default=str), self._now_iso(), work_item_id),
            )
            self._trace(conn, TraceKind.CHECKPOINT, work_item_id=work_item_id,
                        data={"thread_id": thread_id, "step": step, "stage": state.get("stage"),
                              "agent_id": state.get("agent_id"), "control_version": state.get("control_version"),
                              "framework": state.get("framework"),
                              "framework_entrypoint": state.get("framework_entrypoint"),
                              "graph_thread_id": state.get("graph_thread_id"),
                              "graph_checkpoint_id": state.get("graph_checkpoint_id"),
                              "langfuse_trace_id": state.get("langfuse_trace_id")})
            return step

    def _latest_checkpoint(self, work_item_id: str):
        return self.db.fetch_one(
            "SELECT * FROM checkpoints WHERE thread_id=? ORDER BY step DESC LIMIT 1", (f"work:{work_item_id}",)
        )

    def _validate_work(self, work, work_payload: dict[str, Any]) -> None:
        try:
            payload = json.loads(work["payload"])
        except Exception as exc:  # noqa: BLE001
            raise WorkItemInvalid("malformed_work_payload") from exc
        purpose = work["purpose"]
        if purpose == "outreach_legacy":
            if not payload.get("quote_hash"):
                raise WorkItemInvalid("missing_quote_hash")
            if not payload.get("contact_id"):
                raise WorkItemInvalid("missing_contact_id")
            return
        if purpose in {"reply"}:
            if not payload.get("latest_event"):
                raise WorkItemInvalid("missing_inbound_event")
            if not work["prospect_id"]:
                raise WorkItemInvalid("missing_prospect")
        if purpose in {"first_contact", "follow_up", "reprice", "reproposal"}:
            if not work["prospect_id"]:
                raise WorkItemInvalid("missing_prospect")
            if not payload.get("contact_id") and not payload.get("latest_event"):
                raise WorkItemInvalid("missing_contact")
        if purpose == "pilot_signed":
            if not payload.get("pilot_id"):
                raise WorkItemInvalid("missing_pilot")
        if purpose == "pilot_status_update":
            if not payload.get("order_id") and not payload.get("latest_event"):
                raise WorkItemInvalid("missing_order")
        if purpose not in {
            "new_prospect", "reply", "follow_up", "first_contact", "outreach_legacy", "reprice",
            "reproposal", "pilot_signed", "pilot_status_update", "owner_discovery", "weekly_report",
        } and self._work_route(purpose) is None:
            raise WorkItemInvalid(f"unknown_purpose:{purpose}")
        if work["prospect_id"] and not self.db.fetch_one(
            "SELECT 1 FROM prospects WHERE prospect_id=?", (work["prospect_id"],)
        ):
            raise WorkItemInvalid("unknown_prospect")

    def _quarantine_work(self, run: dict[str, Any], work: dict[str, Any], cause: str) -> dict[str, Any]:
        now_iso = self._now_iso()
        with self._write_tx() as conn:
            letter_id = self._record_quarantine(
                conn,
                source_table="work_items",
                source_id=work["work_item_id"],
                cause=cause,
                payload=self._safe_json(work["payload"]),
                ts=now_iso,
            )
            conn.execute(
                "UPDATE work_items SET status=?, failure_cause=?, updated_at=? WHERE work_item_id=?",
                (WorkStatus.DEAD_LETTER.value, cause, now_iso, work["work_item_id"]),
            )
            conn.execute("UPDATE runs SET status='failed', returned_at=? WHERE run_id=?", (now_iso, run["run_id"]))
            conn.execute("UPDATE leases SET status='released' WHERE lease_id=?", (run["lease_id"],))
            self._trace(conn, TraceKind.DEAD_LETTER, work_item_id=work["work_item_id"],
                        prospect_id=work["prospect_id"],
                        data={"letter_id": letter_id, "cause": cause, "source_table": "work_items",
                              "source_id": work["work_item_id"], "quarantined": True})
        return {"status": "quarantined", "work_item_id": work["work_item_id"], "letter_id": letter_id, "cause": cause}

    def _dead_letter_model_work(
        self,
        conn,
        *,
        run: dict[str, Any],
        work: dict[str, Any],
        cause: str,
        details: dict[str, Any],
        now_iso: str,
        retry_count: int,
    ) -> dict[str, Any]:
        letter_id = self._record_quarantine(
            conn,
            source_table="work_items",
            source_id=work["work_item_id"],
            cause=cause,
            payload=self._safe_json(work["payload"]),
            ts=now_iso,
        )
        conn.execute(
            "UPDATE work_items SET status=?, failure_cause=?, next_retry_at=NULL, updated_at=? "
            "WHERE work_item_id=?",
            (WorkStatus.DEAD_LETTER.value, cause, now_iso, work["work_item_id"]),
        )
        conn.execute(
            "UPDATE runs SET status='failed', returned_at=? WHERE run_id=?",
            (now_iso, run["run_id"]),
        )
        conn.execute(
            "UPDATE leases SET status='released' WHERE lease_id=?",
            (run["lease_id"],),
        )
        self._trace(
            conn,
            TraceKind.DEAD_LETTER,
            work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"],
            data={
                "event": "model_dead_letter",
                "letter_id": letter_id,
                "cause": cause,
                "error_class": details["error_class"],
                "status_code": details["status_code"],
                "source_table": "work_items",
                "source_id": work["work_item_id"],
                "retry_count": retry_count,
                "external_effect": False,
            },
        )
        return {
            "status": "dead_lettered",
            "work_item_id": work["work_item_id"],
            "letter_id": letter_id,
            "cause": cause,
            "error_class": details["error_class"],
            "status_code": details["status_code"],
            "model_failure": True,
        }

    def _handle_model_failure(
        self,
        run: dict[str, Any],
        work: dict[str, Any],
        exc: BaseException,
    ) -> dict[str, Any]:
        details = self._model_failure_details(exc)
        if details is None:
            raise exc
        error_class = details["error_class"]
        if error_class not in {TRANSIENT, PROVIDER_BLOCKED, PERMANENT}:
            error_class = TRANSIENT
            details = {**details, "error_class": error_class}
        cause = f"model_{error_class}:{details['detail']}"
        now_iso = self._now_iso()
        with self._write_tx() as conn:
            fresh = conn.execute(
                "SELECT retry_count FROM work_items WHERE work_item_id=?",
                (work["work_item_id"],),
            ).fetchone()
            retry_count = int(fresh["retry_count"] or 0) if fresh is not None else int(work.get("retry_count") or 0)

            if error_class == PERMANENT:
                return self._dead_letter_model_work(
                    conn,
                    run=run,
                    work=work,
                    cause=cause,
                    details=details,
                    now_iso=now_iso,
                    retry_count=retry_count,
                )

            if error_class == TRANSIENT:
                if retry_count >= len(MODEL_RETRY_DELAY_SECONDS):
                    return self._dead_letter_model_work(
                        conn,
                        run=run,
                        work=work,
                        cause=cause,
                        details=details,
                        now_iso=now_iso,
                        retry_count=retry_count,
                    )
                delay = MODEL_RETRY_DELAY_SECONDS[retry_count]
                next_retry_count = retry_count + 1
            else:
                delay = MODEL_PROVIDER_BLOCKED_RETRY_SECONDS
                next_retry_count = retry_count

            next_retry_at = self._wall_iso_after(delay)
            conn.execute(
                "UPDATE work_items SET status=?, failure_cause=?, next_retry_at=?, retry_count=?, "
                "updated_at=? WHERE work_item_id=?",
                (
                    WorkStatus.DEFERRED.value,
                    cause,
                    next_retry_at,
                    next_retry_count,
                    now_iso,
                    work["work_item_id"],
                ),
            )
            conn.execute(
                "UPDATE runs SET status='deferred', returned_at=? WHERE run_id=?",
                (now_iso, run["run_id"]),
            )
            conn.execute(
                "UPDATE leases SET status='released' WHERE lease_id=?",
                (run["lease_id"],),
            )
            self._trace(
                conn,
                TraceKind.ERROR,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                data={
                    "event": "model_deferred",
                    "reason": cause,
                    "cause": cause,
                    "error_class": error_class,
                    "status_code": details["status_code"],
                    "retry_count": next_retry_count,
                    "retry_delay_seconds": delay,
                    "next_retry_at": next_retry_at,
                    "model_calls": 0,
                },
            )
            return {
                "status": "deferred",
                "work_item_id": work["work_item_id"],
                "reason": cause,
                "cause": cause,
                "error_class": error_class,
                "status_code": details["status_code"],
                "next_retry_at": next_retry_at,
                "retry_count": next_retry_count,
                "model_failure": True,
            }

    @staticmethod
    def _safe_json(value: Any) -> dict[str, Any]:
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except Exception:  # noqa: BLE001
            return {"raw": value}

    def process_next(self) -> dict[str, Any] | None:
        """Run one queued work item, then flush telemetry without masking errors."""
        try:
            return self._process_next_impl()
        finally:
            try:
                self._drain_pending_observations()
                self.telemetry.flush()
            except Exception:
                pass

    def _process_next_impl(self) -> dict[str, Any] | None:
        """Claim and run one queued work item under a fenced prospect lease.

        Expired leases are recovered before selection. A queued item whose scope
        already holds an active lease is skipped so other scopes (prospects) can
        still make progress.
        """
        if self.is_stopped():
            self._trace_now(
                TraceKind.ROUTING,
                data={"event": "run_blocked_stopped", "stopped": True, "model_calls": 0},
            )
            return {"status": "stopped"}
        now = self._now()
        now_iso = iso(now)
        claimed = None
        with self._write_tx() as conn:
            # Recover crashed runs before looking for claimable work.
            self._recover_expired_leases_in_tx(conn, now, now_iso)
            claimable_sql = (
                "SELECT w.* FROM work_items w WHERE w.status=? AND NOT EXISTS ("
                "SELECT 1 FROM leases l WHERE l.status='active' "
                "AND l.prospect_id=COALESCE(w.prospect_id, '_business')"
                ") ORDER BY w.created_at, w.rowid LIMIT 1"
            )
            while claimed is None:
                row = conn.execute(claimable_sql, (WorkStatus.QUEUED.value,)).fetchone()
                if row is None:
                    blocked = conn.execute(
                        "SELECT * FROM work_items WHERE status=? ORDER BY created_at, rowid LIMIT 1",
                        (WorkStatus.QUEUED.value,),
                    ).fetchone()
                    if blocked is not None:
                        return {
                            "status": "skipped_active_lease",
                            "work_item_id": blocked["work_item_id"],
                            "prospect_id": blocked["prospect_id"],
                        }
                    return None
                work = dict(row)
                scope_id = work["prospect_id"] or "_business"
                version_row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS v FROM leases WHERE prospect_id=?", (scope_id,)
                ).fetchone()
                lease_id = self._id("lease")
                run_id = self._id("run")
                expires_at = iso(now + timedelta(seconds=self.settings.lease_ttl_seconds))
                try:
                    conn.execute(
                        "INSERT INTO leases(lease_id, prospect_id, run_id, acquired_at, expires_at, status, version) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (lease_id, scope_id, run_id, now_iso, expires_at, "active", int(version_row["v"] or 0) + 1),
                    )
                except sqlite3.IntegrityError:
                    # Another writer won the unique active lease; retry another scope.
                    still_active = conn.execute(
                        "SELECT 1 FROM leases WHERE prospect_id=? AND status='active'", (scope_id,)
                    ).fetchone()
                    if still_active is not None:
                        continue
                    return {
                        "status": "skipped_active_lease",
                        "work_item_id": work["work_item_id"],
                        "prospect_id": work["prospect_id"],
                    }
                conn.execute(
                    "UPDATE work_items SET status=?, updated_at=? WHERE work_item_id=?",
                    (WorkStatus.PROCESSING.value, now_iso, work["work_item_id"]),
                )
                control = self._control(conn)
                conn.execute(
                    "INSERT INTO runs(run_id, lease_id, prospect_id, work_item_id, agent_id, status, control_version, "
                    "started_at, payload) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        lease_id,
                        work["prospect_id"],
                        work["work_item_id"],
                        None,
                        "running",
                        int(control["control_version"]),
                        now_iso,
                        "{}",
                    ),
                )
                run_row = dict(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
                lease_row = dict(conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone())
                claimed = (run_row, work, lease_row)

        run_row, work, lease_row = claimed
        try:
            return self._execute_run(run_row, work, lease_row)
        except WorkItemInvalid as exc:
            return self._quarantine_work(run_row, work, exc.cause)
        except WorkDeferred as exc:
            now_iso2 = self._now_iso()
            failure_cause = exc.reason
            if exc.reason.startswith("spend:"):
                try:
                    owner_version = self.registry.owner().version
                    failure_cause = (
                        f"{exc.reason}:owner={owner_version}:day={self._now().date().isoformat()}"
                    )
                except Exception:
                    pass
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE work_items SET status=?, failure_cause=?, updated_at=? WHERE work_item_id=?",
                    (WorkStatus.DEFERRED.value, failure_cause, now_iso2, work["work_item_id"]),
                )
                conn.execute("UPDATE runs SET status='deferred', returned_at=? WHERE run_id=?", (now_iso2, run_row["run_id"]))
                conn.execute("UPDATE leases SET status='released' WHERE lease_id=?", (run_row["lease_id"],))
                self._trace(conn, TraceKind.SPEND, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            data={"event": "work_deferred", "reason": exc.reason, "model_calls": 0})
            return {"status": "deferred", "work_item_id": work["work_item_id"], "reason": exc.reason}
        except FencedRun as exc:
            with self._write_tx() as conn:
                current = conn.execute("SELECT status FROM runs WHERE run_id=?", (run_row["run_id"],)).fetchone()
                if current and current["status"] == "running":
                    conn.execute("UPDATE runs SET status='fenced', returned_at=? WHERE run_id=?",
                                 (self._now_iso(), run_row["run_id"]))
                conn.execute(
                    "UPDATE work_items SET status=?, updated_at=? WHERE work_item_id=? AND status=?",
                    (WorkStatus.QUEUED.value, self._now_iso(), work["work_item_id"], WorkStatus.PROCESSING.value),
                )
                conn.execute("UPDATE leases SET status='released' WHERE lease_id=? AND status='active'",
                             (run_row["lease_id"],))
                self._trace(conn, TraceKind.CONTROL, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            data={"event": "run_fenced", "reason": exc.reason, "run_id": run_row["run_id"]})
            return {"status": "fenced", "work_item_id": work["work_item_id"], "reason": exc.reason}
        except (ModelProviderError, PromptBudgetExceeded) as exc:
            return self._handle_model_failure(run_row, work, exc)
        except Exception as exc:  # noqa: BLE001 - leave durable state for restart recovery
            self._trace_now(TraceKind.ERROR, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            data={"event": "work_error", "error_type": type(exc).__name__, "message": str(exc)[:300],
                                  "run_id": run_row["run_id"]})
            return {"status": "error", "work_item_id": work["work_item_id"], "error": type(exc).__name__,
                    "message": str(exc)[:300]}

    def _finish_run(self, run_id: str, lease_id: str, work_item_id: str, status: str = "done") -> None:
        now = self._now()
        now_iso = iso(now)
        with self._write_tx() as conn:
            run_row = conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            lease_row = conn.execute(
                "SELECT status, expires_at FROM leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            lease_active = bool(
                lease_row is not None
                and lease_row["status"] == "active"
                and parse_iso(lease_row["expires_at"]) > now
            )
            if run_row is None or run_row["status"] != "running" or not lease_active:
                # A fenced/expired run must not overwrite work owned by a newer run.
                self._trace(
                    conn,
                    TraceKind.CONTROL,
                    work_item_id=work_item_id,
                    data={
                        "event": "stale_run_not_finalized",
                        "run_id": run_id,
                        "lease_id": lease_id,
                        "run_status": run_row["status"] if run_row is not None else None,
                        "lease_status": lease_row["status"] if lease_row is not None else None,
                    },
                )
                return
            conn.execute("UPDATE runs SET status='returned', returned_at=? WHERE run_id=?", (now_iso, run_id))
            conn.execute("UPDATE work_items SET status=?, updated_at=? WHERE work_item_id=?",
                         (WorkStatus.DONE.value, now_iso, work_item_id))
            conn.execute("UPDATE leases SET status='released' WHERE lease_id=? AND status='active'", (lease_id,))
            self._trace(conn, TraceKind.ROUTING, work_item_id=work_item_id, data={"event": "run_completed", "run_id": run_id})

    def _execute_run(self, run: dict[str, Any], work: dict[str, Any], lease: dict[str, Any]) -> dict[str, Any]:
        work_payload = self._safe_json(work["payload"])
        self._freeze_reply_purpose(work, work_payload)
        self._validate_work(work, work_payload)
        purpose = work["purpose"]
        run_id = run["run_id"]
        now_iso = self._now_iso()
        injection_patterns = self._work_injection_patterns(work_payload)
        if injection_patterns and not isinstance(work_payload.get("injection_patterns"), list):
            self._trace_now(
                TraceKind.INGRESS,
                work_item_id=work["work_item_id"],
                prospect_id=work.get("prospect_id"),
                data={
                    "event": "injection_suspected",
                    "work_item_id": work["work_item_id"],
                    "patterns": injection_patterns,
                    "pattern_names": injection_patterns,
                    "model_calls": 0,
                },
            )

        # Checkpoint continuation: a delegated specialist task already recorded survives restart.
        latest_cp = self._latest_checkpoint(work["work_item_id"])
        pending_delegation = None
        if latest_cp is not None:
            state = self._safe_json(latest_cp["state"])
            if state.get("stage") == "awaiting_specialist" and int(state.get("control_version", -1)) == int(run["control_version"]):
                pending_delegation = state.get("delegation")

        def check_control() -> None:
            ctrl = self._control()
            if ctrl["stopped"]:
                raise FencedRun("stopped")
            if int(ctrl["control_version"]) != int(run["control_version"]):
                raise FencedRun("control_version_changed")

        check_control()

        route_entry = self._work_route(purpose)
        lead_required = bool(route_entry and route_entry[1].via_lead)
        if purpose == "reply" and self.routing == "lead":
            lead_required = True

        specialist_agent: str
        task_kind: str
        variant: str | None = None
        delegation = pending_delegation
        if pending_delegation is not None:
            specialist_agent = pending_delegation["to_agent_id"]
            task_kind = pending_delegation["task_kind"]
            _target, reject_reason = self._delegation_target(specialist_agent, task_kind)
            if reject_reason is not None:
                self._trace_now(
                    TraceKind.DELEGATION,
                    work_item_id=work["work_item_id"],
                    prospect_id=work["prospect_id"],
                    agent_id="lead",
                    data={"event": "delegation_rejected", "reason": reject_reason,
                          "to_agent_id": specialist_agent, "task_kind": task_kind,
                          "phase": "pending_resume"},
                )
                raise WorkItemInvalid(f"invalid_pending_delegation:{reject_reason}")
        elif lead_required:
            delegation = self._run_lead_plan(run, work, work_payload, work_item_in_tx=None)
            if delegation is None:
                # Invalid or empty Lead output: no external effect.
                self._finish_run(run_id, run["lease_id"], work["work_item_id"])
                return {"status": "done", "work_item_id": work["work_item_id"], "delegations": 0}
            specialist_agent = delegation["to_agent_id"]
            task_kind = delegation["task_kind"]
        else:
            if route_entry is None:
                raise WorkItemInvalid(f"no_route:{purpose}")
            route_agent, route = route_entry
            specialist_agent = route_agent.agent_id
            task_kind = route.task_kind
            variant = route.variant

        check_control()
        if variant is None and task_kind in {"engagement.first_contact", "engagement.follow_up"}:
            variant = "first_contact" if task_kind.endswith("first_contact") else "follow_up"
        elif variant is None and task_kind == "engagement.reply":
            variant = "reply"

        proposals = self._invoke_agent(
            run,
            work,
            work_payload,
            agent_id=specialist_agent,
            task_kind=task_kind,
            variant=variant,
            nested=bool(lead_required or pending_delegation is not None),
            delegation=delegation,
            injection_patterns=injection_patterns,
        )
        check_control()
        results = []
        for proposal in proposals:
            results.append(self.commit_proposal(run_id, proposal))
        self._assert_run_lease(run)
        rejected_reply_outcome = self._handle_rejected_reply_outcome(
            run, work, work_payload, proposals, results
        )
        if rejected_reply_outcome and rejected_reply_outcome.get("status") == "deferred":
            return rejected_reply_outcome
        runtime_session = next(
            (
                session
                for session in reversed(self.agent_runtime.sessions())
                if session.get("work_item_id") == work["work_item_id"]
                and session.get("agent_id") == specialist_agent
            ),
            {},
        )
        self._save_checkpoint(
            work["work_item_id"],
            {
                "stage": "specialist_returned" if results else "invalid_model_output",
                "agent_id": specialist_agent,
                "task_kind": task_kind,
                "proposal_ids": [p.proposal_id for p in proposals],
                "control_version": int(run["control_version"]),
                "framework": runtime_session.get("framework", FRAMEWORK_NAME),
                "framework_entrypoint": runtime_session.get("framework_entrypoint", FRAMEWORK_ENTRYPOINT),
                "graph_thread_id": runtime_session.get("thread_id"),
                "graph_checkpoint_id": runtime_session.get("checkpoint_id"),
                "langfuse_trace_id": runtime_session.get("langfuse_trace_id"),
            },
            run=run,
        )
        self._finish_run(run_id, run["lease_id"], work["work_item_id"])
        result = {
            "status": "done",
            "work_item_id": work["work_item_id"],
            "agent_id": specialist_agent,
            "task_kind": task_kind,
            "proposals": [p.proposal_id for p in proposals],
            "results": results,
        }
        if rejected_reply_outcome and rejected_reply_outcome.get("status") == "handed_to_owner":
            result["reply_handoff"] = rejected_reply_outcome
            result["handed_to_owner"] = True
        return result

    def _handle_rejected_reply_outcome(
        self,
        run: dict[str, Any],
        work: dict[str, Any],
        work_payload: dict[str, Any],
        proposals: list[Proposal],
        results: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Retry a rejected reply a bounded number of times, then notify the owner."""
        if work.get("purpose") not in {"reply", "reproposal"}:
            return None
        rejected: list[tuple[Proposal, dict[str, Any]]] = []
        reply_committed = False
        for proposal, result in zip(proposals, results):
            if proposal.kind not in (ProposalKind.MESSAGE, ProposalKind.QUOTE):
                continue
            status = result.get("status")
            if status == "committed":
                reply_committed = True
            elif status == "rejected":
                reason = str(result.get("reason") or "rejected")
                if reason not in REJECTED_REPLY_TERMINAL_REASONS:
                    rejected.append((proposal, result))
        if reply_committed or not rejected:
            return None
        work_item_id = work["work_item_id"]
        last_proposal, last_result = rejected[-1]
        reason = str(last_result.get("reason") or "rejected")
        now_iso = self._now_iso()
        fresh = self.db.fetch_one(
            "SELECT payload FROM work_items WHERE work_item_id=?", (work_item_id,)
        )
        fresh_payload = self._safe_json(fresh["payload"]) if fresh is not None else dict(work_payload)
        rejection_count = int(fresh_payload.get("reply_rejection_count") or 0) + 1
        fresh_payload["reply_rejection_count"] = rejection_count
        fresh_payload["reply_rejection_reason"] = reason
        if rejection_count <= REJECTED_REPLY_MAX_RETRIES:
            next_retry_at = self._wall_iso_after(0)
            failure_cause = f"reply_rejected:{reason}"
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE work_items SET payload=?, status=?, failure_cause=?, next_retry_at=?, "
                    "updated_at=? WHERE work_item_id=?",
                    (
                        json.dumps(fresh_payload, sort_keys=True),
                        WorkStatus.DEFERRED.value,
                        failure_cause,
                        next_retry_at,
                        now_iso,
                        work_item_id,
                    ),
                )
                conn.execute(
                    "UPDATE runs SET status='deferred', returned_at=? WHERE run_id=?",
                    (now_iso, run["run_id"]),
                )
                conn.execute(
                    "UPDATE leases SET status='released' WHERE lease_id=?",
                    (run["lease_id"],),
                )
                self._trace(
                    conn,
                    TraceKind.ERROR,
                    work_item_id=work_item_id,
                    prospect_id=work.get("prospect_id"),
                    agent_id=last_proposal.agent_id,
                    data={
                        "event": "reply_rejected_retry_deferred",
                        "proposal_id": last_proposal.proposal_id,
                        "reason": reason,
                        "rejection_count": rejection_count,
                        "max_retries": REJECTED_REPLY_MAX_RETRIES,
                        "next_retry_at": next_retry_at,
                        "external_effect": False,
                    },
                )
            return {
                "status": "deferred",
                "work_item_id": work_item_id,
                "proposal_id": last_proposal.proposal_id,
                "reason": reason,
                "reply_rejection_count": rejection_count,
                "max_retries": REJECTED_REPLY_MAX_RETRIES,
                "next_retry_at": next_retry_at,
            }
        # Bounded retries are exhausted: hand the prospect to the owner with a durable notice.
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE work_items SET payload=?, failure_cause=?, updated_at=? WHERE work_item_id=?",
                (
                    json.dumps(fresh_payload, sort_keys=True),
                    f"reply_rejected_handed_to_owner:{reason}",
                    now_iso,
                    work_item_id,
                ),
            )
            notice_action_id = self._insert_owner_notice_action(
                conn,
                action_ref=f"rejected_reply:{work_item_id}",
                title="Reply rejected by checks",
                body=(
                    f"A reply for prospect {work.get('prospect_id')} was rejected by the checks "
                    f"{rejection_count} time(s) ({reason}). Bounded retries are exhausted; "
                    f"the prospect is handed to the owner."
                ),
                prospect_id=work.get("prospect_id"),
                now_iso=now_iso,
                metadata={
                    "work_item_id": work_item_id,
                    "proposal_id": last_proposal.proposal_id,
                    "reason": reason,
                    "rejection_count": rejection_count,
                    "max_retries": REJECTED_REPLY_MAX_RETRIES,
                },
            )
            opp = self._opportunity_row(
                conn, work.get("prospect_id"), fresh_payload.get("opportunity_id")
            )
            if opp is not None:
                self._update_opportunity(
                    conn,
                    opp["opportunity_id"],
                    stage="handed_to_owner",
                    outcome="handed_to_owner",
                    handoff_reason="reply_rejected_by_checks",
                    next_follow_up_at=None,
                    fields={
                        "last_rejected_reply_reason": reason,
                        "rejected_reply_work_item_id": work_item_id,
                    },
                )
            self._trace(
                conn,
                TraceKind.PROPOSAL,
                work_item_id=work_item_id,
                prospect_id=work.get("prospect_id"),
                agent_id=last_proposal.agent_id,
                action_id=notice_action_id,
                data={
                    "event": "reply_rejected_handed_to_owner",
                    "proposal_id": last_proposal.proposal_id,
                    "reason": reason,
                    "rejection_count": rejection_count,
                    "max_retries": REJECTED_REPLY_MAX_RETRIES,
                    "owner_notice_action_id": notice_action_id,
                    "external_effect": False,
                },
            )
        return {
            "status": "handed_to_owner",
            "work_item_id": work_item_id,
            "proposal_id": last_proposal.proposal_id,
            "reason": reason,
            "reply_rejection_count": rejection_count,
            "owner_notice_action_id": notice_action_id,
        }

    def _run_lead_plan(
        self,
        run: dict[str, Any],
        work: dict[str, Any],
        work_payload: dict[str, Any],
        work_item_in_tx: str | None = None,
    ) -> dict[str, Any] | None:
        raw = self._gather_raw(work, work_payload, agent_id="lead", task_kind="lead.plan")
        agent = self.registry.agent("lead")
        try:
            ctx = self.assembler.assemble(
                agent=agent,
                task_kind="lead.plan",
                variant=None,
                task={"purpose": work["purpose"]},
                raw=raw,
                extra_tool_schemas=scratch_tool_schemas(),
                reserve_tokens=352,
            )
        except RequiredContextMissing as exc:
            self._trace_now(TraceKind.ERROR, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id="lead", data={"event": "required_context_missing", "detail": str(exc)[:300]})
            raise WorkItemInvalid(f"missing_required_context:{str(exc)[:160]}") from exc
        except ContextBudgetExceeded as exc:
            self._trace_now(TraceKind.ERROR, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id="lead", data={"event": "context_budget_exceeded", "detail": str(exc)[:300]})
            raise WorkItemInvalid(f"context_budget_exceeded:{str(exc)[:160]}") from exc
        self._record_context_trace(run, work, "lead", "lead.plan", ctx)
        model_task = self._model_task(agent, "lead.plan", ctx, work, work_payload, run, variant=None)
        result = self._run_structured_model(
            run=run,
            work=work,
            work_payload=work_payload,
            agent=agent,
            task_kind="lead.plan",
            variant=None,
            ctx=ctx,
            model_task=model_task,
            top_level=True,
        )
        output = result.output if isinstance(result.output, dict) else {}
        delegations = output.get("delegations")
        if not isinstance(delegations, list) or not delegations:
            from_tools = [
                candidate for candidate in result.tool_candidates
                if isinstance(candidate, dict) and candidate.get("type") == "delegation"
            ]
            if from_tools:
                delegations = [from_tools[-1]]
            else:
                self._trace_now(TraceKind.PROPOSAL, work_item_id=work["work_item_id"], agent_id="lead",
                                data={"event": "lead_invalid_output", "reason": "missing_delegations",
                                      "framework": FRAMEWORK_NAME, "framework_entrypoint": FRAMEWORK_ENTRYPOINT})
                return None
        raw_del = delegations[0]
        if not isinstance(raw_del, dict):
            return None
        to_agent = raw_del.get("to_agent_id")
        task_kind = raw_del.get("task_kind")
        _target, reject_reason = self._delegation_target(to_agent, task_kind)
        if reject_reason is not None:
            self._trace_now(TraceKind.DELEGATION, work_item_id=work["work_item_id"], agent_id="lead",
                            data={"event": "delegation_rejected", "reason": reject_reason,
                                  "to_agent_id": to_agent, "task_kind": task_kind,
                                  "framework": FRAMEWORK_NAME, "framework_entrypoint": FRAMEWORK_ENTRYPOINT})
            return None
        raw_refs = raw_del.get("input_refs")
        input_refs = list(raw_refs)[:20] if isinstance(raw_refs, list) else []
        delegation = {
            "delegation_id": self._id("del"),
            "from_agent_id": "lead",
            "to_agent_id": to_agent,
            "task_kind": task_kind,
            "objective": str(raw_del.get("objective", ""))[:400],
            "input_refs": input_refs,
            "causal_work_item_id": work["work_item_id"],
        }
        self._assert_run_lease(run)
        self._save_checkpoint(
            work["work_item_id"],
            {
                "stage": "awaiting_specialist",
                "agent_id": "lead",
                "delegation": delegation,
                "control_version": int(run["control_version"]),
                "framework": result.framework,
                "framework_entrypoint": result.framework_entrypoint,
                "graph_thread_id": result.graph_thread_id,
                "graph_checkpoint_id": result.graph_checkpoint_id,
                "langfuse_trace_id": result.langfuse_trace_id,
            },
            run=run,
        )
        with self._write_tx() as conn:
            conn.execute("UPDATE runs SET agent_id='lead' WHERE run_id=?", (run["run_id"],))
            conn.execute("UPDATE runs SET payload=? WHERE run_id=?", (
                json.dumps({"delegation": delegation}, sort_keys=True), run["run_id"]))
            self._trace(
                conn,
                TraceKind.DELEGATION,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                agent_id="lead",
                data={
                    "event": "delegated",
                    **delegation,
                    "framework": result.framework,
                    "framework_entrypoint": result.framework_entrypoint,
                    "graph_thread_id": result.graph_thread_id,
                    "graph_checkpoint_id": result.graph_checkpoint_id,
                    "langfuse_trace_id": result.langfuse_trace_id,
                    "graph_run_id": result.graph_run_id,
                },
            )
        if "crash_after_lead" in self.faults:
            self.faults.discard("crash_after_lead")
            raise RuntimeError("simulated crash after lead checkpoint")
        return delegation

    def _allowed_proposal_kinds(self, agent) -> set[str]:
        if agent.proposal_kinds:
            return set(agent.proposal_kinds)
        mapped: set[str] = set()
        for tool in agent.tools:
            name = tool.name.lower()
            if not any(token in name for token in ("propose", "emit", "record", "ask", "delegate")):
                continue
            if "delegat" in name or "task" in name:
                continue
            for keywords, kind in TOOL_KIND_KEYWORDS:
                if any(keyword in name for keyword in keywords):
                    mapped.add(kind)
                    break
        if mapped:
            return mapped
        # Unknown custom tools without a proposal contract may only emit internal findings.
        return {"research_finding", "owner_discovery_question"}

    def _delegation_target(self, to_agent: Any, task_kind: Any):
        if not isinstance(to_agent, str) or not to_agent:
            return None, "unknown_agent"
        try:
            target = self.registry.agent(to_agent)
        except (RegistryValidationError, TypeError):
            return None, "unknown_agent"
        valid_task_kind = isinstance(task_kind, str) and bool(task_kind.strip()) and len(task_kind) <= 120
        if (
            not valid_task_kind
            or to_agent == "lead"
            or target.status != "active"
        ):
            return None, "task_not_allowed_for_agent"
        if target.task_kinds and task_kind not in target.task_kinds:
            return None, "task_not_allowed_for_agent"
        return target, None

    def _work_route(self, purpose: str):
        """Return the active registry agent and route entry for a work purpose."""
        for agent in self.registry.agents():
            if agent.status != "active":
                continue
            for route in agent.routes:
                if route.purpose == purpose:
                    return agent, route
        return None

    def _active_product_ids(self) -> list[str]:
        return [record.entry_id for record in self.registry.list_records("product")]

    def _canonical_product_id(self, value: Any) -> str | None:
        """Resolve a product id or need_type alias against registered entries."""
        if value is None:
            return None
        raw = str(value).strip()
        if not raw:
            return None
        ids = self._active_product_ids()
        if raw in ids:
            return raw
        underscored = raw.replace("-", "_")
        hyphenated = raw.replace("_", "-")
        if hyphenated in ids:
            return hyphenated
        if underscored in ids:
            return underscored
        return raw

    def _product_alias_id(self, value: Any) -> str | None:
        """Return a registered product id for an alias, or None if unknown."""
        canonical = self._canonical_product_id(value)
        if canonical and canonical in self._active_product_ids():
            return canonical
        return None

    def _default_product_id(self) -> str | None:
        """Return the flagged default active product, else the first active entry."""
        active = []
        for record in self.registry.list_records("product"):
            product = validate_entry("product", record.data)
            if product.status == "active":
                active.append(product)
        for product in active:
            if product.is_default:
                return product.product_id
        if active:
            return active[0].product_id
        return None

    def _assert_run_lease(self, run: dict[str, Any]) -> None:
        lease = self.db.fetch_one("SELECT * FROM leases WHERE lease_id=?", (run["lease_id"],))
        now = self._now()
        if (
            lease is None
            or lease["status"] != "active"
            or parse_iso(lease["expires_at"]) <= now
        ):
            raise FencedRun("stale_lease")
        run_row = self.db.fetch_one("SELECT status FROM runs WHERE run_id=?", (run["run_id"],))
        if run_row is not None and run_row["status"] != "running":
            raise FencedRun("stale_lease")

    def _contact_id_for_work(self, work: dict[str, Any], work_payload: dict[str, Any]) -> str | None:
        contact_id = work_payload.get("contact_id") or (work_payload.get("latest_event") or {}).get("contact_id")
        if contact_id:
            return str(contact_id)
        with self.db.read() as conn:
            opp = self._opportunity_row(conn, work.get("prospect_id"), work_payload.get("opportunity_id"))
            if opp is not None and opp["contact_id"]:
                return str(opp["contact_id"])
            prospect = self._prospect_dict(conn, work.get("prospect_id"))
            if prospect and prospect.get("primary_contact_id"):
                return str(prospect["primary_contact_id"])
        return None

    def _run_structured_model(
        self,
        *,
        run: dict[str, Any],
        work: dict[str, Any],
        work_payload: dict[str, Any],
        agent,
        task_kind: str,
        variant: str | None,
        ctx,
        model_task: ModelTask,
        top_level: bool,
    ) -> RuntimeResult:
        reservation_id = self._reserve_spend(agent, ctx, work, run)
        try:
            self._assert_run_lease(run)
            ctrl = self._control()
            if ctrl["stopped"]:
                self.spend.release(reservation_id, "stopped_before_model_call")
                raise FencedRun("stopped")
        except Exception:
            self.spend.release(reservation_id, "fenced_before_model_call")
            raise

        def control_check() -> None:
            self._assert_run_lease(run)
            ctrl_now = self._control()
            if ctrl_now["stopped"] or int(ctrl_now["control_version"]) != int(run["control_version"]):
                raise FencedRun("control_version_changed")

        flow_trace_id = self._flow_trace_id_for_work(work["work_item_id"], work_payload)
        invocation = RuntimeInvocation(
            agent=agent,
            task_kind=task_kind,
            variant=variant,
            model_task=model_task,
            ctx=ctx,
            work=work,
            work_payload=work_payload,
            run=run,
            top_level=top_level,
            flow_trace_id=flow_trace_id,
            contact_id=self._contact_id_for_work(work, work_payload),
            control_check=control_check,
        )
        event_start = self._model_event_count()
        try:
            result = self.agent_runtime.invoke(invocation)
        except FencedRun as exc:
            partial = list(getattr(exc, "partial_usage", None) or [])
            if partial:
                self._settle_partial_usage(
                    reservation_id, partial, agent, "fenced_settlement_failed"
                )
            else:
                self.spend.release(reservation_id, "fenced_before_model_usage")
            self._trace_model_events(run, work, agent.agent_id, event_start)
            self._trace_now(
                TraceKind.CONTROL,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                agent_id=agent.agent_id,
                data={
                    "event": "model_fenced",
                    "reason": exc.reason,
                    "usage_rows_recording": len(partial),
                    "framework": FRAMEWORK_NAME,
                    "framework_entrypoint": FRAMEWORK_ENTRYPOINT,
                },
            )
            raise
        except Exception as exc:
            model_failure = self._model_failure_details(exc)
            partial = list(getattr(exc, "partial_usage", None) or [])
            if model_failure is not None and partial:
                self._settle_partial_usage(
                    reservation_id, partial, agent, "model_call_failed"
                )
            else:
                self.spend.release(reservation_id, "model_call_failed")
            self._trace_model_events(run, work, agent.agent_id, event_start)
            error_data: dict[str, Any] = {
                "event": "model_error",
                "error_type": type(exc).__name__,
                "framework": FRAMEWORK_NAME,
                "framework_entrypoint": FRAMEWORK_ENTRYPOINT,
            }
            if model_failure is not None:
                error_data.update(
                    {
                        "error_class": model_failure["error_class"],
                        "status_code": model_failure["status_code"],
                        "retry_after": model_failure["retry_after"],
                        "cause": f"model_{model_failure['error_class']}:{model_failure['detail']}",
                    }
                )
            self._trace_now(
                TraceKind.ERROR,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                agent_id=agent.agent_id,
                data=error_data,
            )
            raise
        self._trace_model_events(run, work, agent.agent_id, event_start)
        if result.checkpoint_reused:
            self.spend.release(reservation_id, "checkpoint_reused")
        else:
            self.spend.settle(
                reservation_id,
                actual_usd=result.usage.cost_usd,
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                model=result.model,
            )
        self._record_agent_run_trace(run, work, agent.agent_id, task_kind, variant, result)
        for usage_row in result.model_calls:
            self._trace_model_call(run, work, agent.agent_id, task_kind, result, usage_row=usage_row)
        self._assert_run_lease(run)
        ctrl_after = self._control()
        if ctrl_after["stopped"] or int(ctrl_after["control_version"]) != int(run["control_version"]):
            raise FencedRun("control_version_changed")
        if "crash_after_graph" in self.faults:
            self.faults.discard("crash_after_graph")
            raise RuntimeError("simulated crash after graph checkpoint")
        return result

    def _record_agent_run_trace(self, run, work, agent_id: str, task_kind: str, variant: str | None, result: RuntimeResult) -> None:
        trigger, trigger_detail = self._work_trigger(work)
        self._trace_now(
            TraceKind.AGENT_RUN,
            work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"],
            agent_id=agent_id,
            model=result.model,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            cost_usd=result.usage.cost_usd,
            data={
                "event": "agent_run_completed",
                "trigger": trigger,
                "trigger_detail": trigger_detail,
                "framework": result.framework,
                "framework_entrypoint": result.framework_entrypoint,
                "graph_runtime": result.graph_runtime,
                "graph_runnable": result.graph_runnable,
                "graph_name": result.graph_name,
                "graph_thread_id": result.graph_thread_id,
                "graph_checkpoint_id": result.graph_checkpoint_id,
                "graph_run_id": result.graph_run_id,
                "graph_root_name": result.graph_root_name,
                "checkpoint_path": str(self.agent_runtime.checkpoint_path),
                "langfuse_trace_id": result.langfuse_trace_id,
                "langfuse_run_id": result.langfuse_run_id,
                "resumed_from_checkpoint": result.resumed_from_checkpoint,
                "checkpoint_reused": result.checkpoint_reused,
                "tools_seen": result.tools_seen,
                "observed_tool_batches": result.observed_tool_batches[:10],
                "tool_call_count": len(result.tool_events),
                "model_calls": len(result.model_calls),
                "latency_ms": result.latency_ms,
                "task_kind": task_kind,
                "variant": variant,
                "run_id": run["run_id"],
                "telemetry_enabled": self.telemetry.enabled,
                "telemetry_error": result.telemetry_error,
            },
        )

    def _record_tool_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        now_iso = self._now_iso()
        event_data = dict(event)
        ts = event_data.pop("ts", None) or now_iso
        try:
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT INTO tool_invocations(run_id, agent_id, tool_name, allowed, reason, scope, ts) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        event_data.get("run_id"),
                        event_data.get("agent_id"),
                        event_data.get("tool_name"),
                        1 if event_data.get("allowed") else 0,
                        event_data.get("reason"),
                        event_data.get("scope"),
                        ts,
                    ),
                )
                self._trace(
                    conn,
                    TraceKind.TOOL_CALL,
                    work_item_id=event_data.get("work_item_id"),
                    prospect_id=event_data.get("prospect_id"),
                    agent_id=event_data.get("agent_id"),
                    data={
                        "event": "tool_call",
                        "tool_name": event_data.get("tool_name"),
                        "allowed": bool(event_data.get("allowed")),
                        "reason": event_data.get("reason"),
                        "scope": event_data.get("scope"),
                        "args": event_data.get("args") or {},
                        "result_preview": event_data.get("result_preview"),
                        "framework": FRAMEWORK_NAME,
                        "framework_entrypoint": FRAMEWORK_ENTRYPOINT,
                        "run_id": event_data.get("run_id"),
                        "flow_trace_id": event_data.get("flow_trace_id"),
                    },
                )
        except Exception:
            pass

    def _max_output_tokens(self, agent) -> int:
        configured = int(agent.model.max_output_tokens)
        floor = int(getattr(self.model, "min_output_tokens", 0) or 0)
        return max(configured, floor)

    def _configured_spend_limits(self, owner):
        base = owner.spend_limits
        settings = getattr(self, "settings", None)
        if settings is None or base is None:
            return base
        return SpendLimits(
            total_usd=(
                settings.spend_total_usd
                if settings.spend_total_usd is not None
                else base.total_usd
            ),
            daily_usd=(
                settings.spend_daily_usd
                if settings.spend_daily_usd is not None
                else base.daily_usd
            ),
            per_agent_daily_usd=(
                settings.spend_agent_daily_usd
                if settings.spend_agent_daily_usd is not None
                else base.per_agent_daily_usd
            ),
        )

    def _reserve_spend(self, agent, ctx, work: dict[str, Any], run: dict[str, Any]) -> str:
        owner = self.registry.owner()
        turns = max(1, int(agent.model.max_turns))
        settings = getattr(self, "settings", None)
        agent_daily_limit = (
            settings.spend_agent_daily_usd
            if settings is not None and settings.spend_agent_daily_usd is not None
            else agent.model.daily_cost_limit_usd
        )
        try:
            reservation_id = self.spend.reserve(
                agent_id=agent.agent_id,
                input_tokens=(
                    ctx.measured_tokens + sum(
                        len(json.dumps(schema)) // 4 + 1 for schema in ctx.tool_schemas
                    )
                ) * turns,
                max_output_tokens=self._max_output_tokens(agent) * turns,
                model=agent.model.model,
                limits=self._configured_spend_limits(owner),
                agent_daily_limit_usd=agent_daily_limit,
                run_id=run.get("run_id"),
            )
        except SpendLimitExceeded as exc:
            self._trace_now(
                TraceKind.SPEND,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                agent_id=agent.agent_id,
                data={"event": "spend_denied", "reason": exc.reason, "detail": exc.detail, "model_calls": 0},
            )
            raise WorkDeferred(f"spend:{exc.reason}") from exc
        return reservation_id

    def _work_trigger(self, work: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Describe what started this work item so every agent step records its trigger."""
        payload = self._safe_json(work.get("payload") or "{}")
        latest = payload.get("latest_event") if isinstance(payload.get("latest_event"), dict) else {}
        event_type = latest.get("type") or payload.get("event_type")
        event_id = latest.get("event_id") or work.get("inbound_event_id") or payload.get("event_id")
        scheduled_reason = payload.get("scheduled_reason")
        cause_key = str(work.get("cause_key") or "")
        purpose = str(work.get("purpose") or "")
        if event_id:
            trigger = f"{event_type or 'event'}:{event_id}"
        elif scheduled_reason:
            slot = payload.get("slot")
            trigger = f"scheduler:{scheduled_reason}" + (f":{slot}" if slot else "")
        else:
            trigger = cause_key or purpose or "unknown"
        detail = {
            "purpose": purpose,
            "cause_key": cause_key,
            "event_id": event_id,
            "event_type": event_type,
            "scheduled_reason": scheduled_reason,
            "slot": payload.get("slot"),
            "contact_id": payload.get("contact_id") or latest.get("contact_id"),
            "source": payload.get("source") or latest.get("source"),
            "received_at": latest.get("received_at"),
        }
        return trigger, {k: v for k, v in detail.items() if v is not None}

    def _record_context_trace(self, run, work, agent_id: str, task_kind: str, ctx) -> None:
        trace_data = ctx.trace.model_dump(mode="json")
        trigger, trigger_detail = self._work_trigger(work)
        self._trace_now(
            TraceKind.CONTEXT_ASSEMBLED,
            work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"],
            agent_id=agent_id,
            data={
                "task_kind": task_kind,
                "variant": ctx.variant,
                "agent_version": self.registry.agent(agent_id).version,
                "trigger": trigger,
                "trigger_detail": trigger_detail,
                **trace_data,
            },
        )

    def _model_task(self, agent, task_kind: str, ctx, work: dict[str, Any], work_payload: dict[str, Any], run: dict[str, Any], variant: str | None) -> ModelTask:
        reply_purpose = self._derive_reply_purpose(work, work_payload)
        return ModelTask(
            kind=task_kind,
            agent_id=agent.agent_id,
            model=agent.model.model,
            instructions=ctx.instructions,
            tool_schemas=ctx.tool_schemas,
            sections=[
                {
                    "name": s["name"],
                    "text": s["text"],
                    "source_ids": s["source_ids"],
                    "registry_versions": s["registry_versions"],
                    "tokens": s["tokens"],
                }
                for s in ctx.sections
                if s["name"] != "instructions_and_tools"
            ],
            context=ctx.data,
            task={
                "work_item_id": work["work_item_id"],
                "prospect_id": work["prospect_id"],
                "purpose": work["purpose"],
                "variant": variant,
                "reply_purpose": reply_purpose,
                "now": self._now_iso(),
                "run_id": run["run_id"],
            },
            max_output_tokens=self._max_output_tokens(agent),
            variant=variant,
        )

    def _trace_model_call(self, run, work, agent_id: str, task_kind: str, response, *, usage_row: dict[str, Any] | None = None) -> None:
        runtime_result = response if isinstance(response, RuntimeResult) else None
        if usage_row is not None:
            model_name = str(usage_row.get("model") or response.model)
            input_tokens = int(usage_row.get("input_tokens") or 0)
            output_tokens = int(usage_row.get("output_tokens") or 0)
            cost_usd = float(usage_row.get("cost_usd") or 0.0)
            latency_ms = int(usage_row.get("latency_ms") or 0)
            finish_reason = str(usage_row.get("finish_reason") or "stop")
        else:
            model_name = response.model
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            cost_usd = response.usage.cost_usd
            latency_ms = response.usage.latency_ms
            finish_reason = response.finish_reason
        trigger, trigger_detail = self._work_trigger(work)
        data: dict[str, Any] = {
            "task_kind": task_kind,
            "latency_ms": latency_ms,
            "finish_reason": finish_reason,
            "run_id": run["run_id"],
            "trigger": trigger,
            "trigger_detail": trigger_detail,
        }
        if runtime_result is not None:
            data.update(
                {
                    "framework": runtime_result.framework,
                    "framework_entrypoint": runtime_result.framework_entrypoint,
                    "graph_thread_id": runtime_result.graph_thread_id,
                    "graph_checkpoint_id": runtime_result.graph_checkpoint_id,
                    "graph_run_id": runtime_result.graph_run_id,
                    "langfuse_trace_id": runtime_result.langfuse_trace_id,
                    "tools_seen": runtime_result.tools_seen,
                }
            )
        self._trace_now(
            TraceKind.MODEL_CALL,
            work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"],
            agent_id=agent_id,
            model=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            data=data,
        )

    def _invoke_agent(
        self,
        run: dict[str, Any],
        work: dict[str, Any],
        work_payload: dict[str, Any],
        *,
        agent_id: str,
        task_kind: str,
        variant: str | None,
        nested: bool = False,
        delegation: dict[str, Any] | None = None,
        injection_patterns: list[str] | None = None,
    ) -> list[Proposal]:
        agent = self.registry.agent(agent_id)
        raw = self._gather_raw(work, work_payload, agent_id=agent_id, task_kind=task_kind)
        try:
            ctx = self.assembler.assemble(
                agent=agent,
                task_kind=task_kind,
                variant=variant,
                task={"purpose": work["purpose"]},
                raw=raw,
                extra_tool_schemas=scratch_tool_schemas(),
                reserve_tokens=352,
                delegation=delegation,
                enforce_required=True,
            )
        except RequiredContextMissing as exc:
            self._trace_now(TraceKind.ERROR, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id=agent_id, data={"event": "required_context_missing", "detail": str(exc)[:300]})
            raise WorkItemInvalid(f"missing_required_context:{str(exc)[:160]}") from exc
        except ContextBudgetExceeded as exc:
            self._trace_now(TraceKind.ERROR, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id=agent_id, data={"event": "context_budget_exceeded", "detail": str(exc)[:300]})
            raise WorkItemInvalid(f"context_budget_exceeded:{str(exc)[:160]}") from exc
        self._record_context_trace(run, work, agent_id, task_kind, ctx)
        if ctx.trace.compacted and ctx.trace.compaction_summary:
            with self._write_tx() as conn:
                scope_id = work["prospect_id"] or work["work_item_id"]
                remember(
                    conn,
                    scope="prospect" if work["prospect_id"] else "work",
                    scope_id=scope_id,
                    key="thread_summary",
                    value=ctx.trace.compaction_summary,
                    source=f"work:{work['work_item_id']}",
                    observed_at=self._now_iso(),
                    source_type="compaction_summary",
                )
        model_task = self._model_task(agent, task_kind, ctx, work, work_payload, run, variant)
        result = self._run_structured_model(
            run=run,
            work=work,
            work_payload=work_payload,
            agent=agent,
            task_kind=task_kind,
            variant=variant,
            ctx=ctx,
            model_task=model_task,
            top_level=not nested,
        )
        raw_output = result.output
        if not isinstance(raw_output, dict) or "__non_object__" in raw_output:
            self._trace_now(TraceKind.PROPOSAL, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id=agent_id, data={"event": "invalid_model_output", "reason": "non_object_output"})
            return []
        if not ({"proposal_kind", "kind"} & set(raw_output.keys())):
            for candidate in reversed(result.tool_candidates):
                candidate_args = candidate.get("args") if isinstance(candidate, dict) else None
                if isinstance(candidate_args, dict) and ({"proposal_kind", "kind"} & set(candidate_args.keys())):
                    raw_output = dict(candidate_args)
                    break
        data = dict(raw_output)
        raw_proposal_kind = data.pop("proposal_kind", None)
        raw_kind = data.pop("kind", None)
        kind_values = [value for value in (raw_proposal_kind, raw_kind) if value is not None]
        if not kind_values or not isinstance(kind_values[0], str) or not kind_values[0]:
            self._trace_now(TraceKind.PROPOSAL, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id=agent_id, data={"event": "invalid_model_output", "reason": "missing_kind"})
            return []
        if any(value != kind_values[0] for value in kind_values[1:]):
            self._trace_now(
                TraceKind.PROPOSAL,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                agent_id=agent_id,
                data={
                    "event": "invalid_model_output",
                    "reason": "conflicting_kind",
                    "kind_values": [str(v)[:60] for v in kind_values[:2]],
                    "external_effect": False,
                },
            )
            return []
        kind_raw = kind_values[0]
        if kind_raw not in self._allowed_proposal_kinds(agent):
            self._trace_now(
                TraceKind.PROPOSAL,
                work_item_id=work["work_item_id"],
                prospect_id=work["prospect_id"],
                agent_id=agent_id,
                data={
                    "event": "invalid_model_output",
                    "reason": "proposal_kind_not_allowed_for_role",
                    "kind": str(kind_raw)[:60],
                    "external_effect": False,
                },
            )
            return []
        candidate: dict[str, Any] = {
            "proposal_id": self._id("prop"),
            "kind": kind_raw,
            "agent_id": agent_id,
            "work_item_id": work["work_item_id"],
            "prospect_id": work["prospect_id"],
            "run_id": run["run_id"],
            "lease_id": run["lease_id"],
            "inbound_event_id": work["inbound_event_id"]
            or (work_payload.get("latest_event") or {}).get("event_id")
            or work_payload.get("inbound_event_id"),
            "reply_purpose": self._derive_reply_purpose(work, work_payload),
            "claimed_origin": work_payload.get("claimed_origin"),
        }
        # Untrusted model output may not overwrite runtime-owned identity fields.
        runtime_identity_fields = (
            "proposal_id",
            "agent_id",
            "work_item_id",
            "prospect_id",
            "run_id",
            "lease_id",
            "inbound_event_id",
            "reply_purpose",
            "claimed_origin",
        )
        for field_name in runtime_identity_fields:
            if field_name not in data:
                continue
            model_value = data[field_name]
            runtime_value = candidate.get(field_name)
            if model_value != runtime_value:
                self._trace_now(
                    TraceKind.PROPOSAL,
                    work_item_id=work["work_item_id"],
                    prospect_id=work["prospect_id"],
                    agent_id=agent_id,
                    data={
                        "event": "invalid_model_output",
                        "reason": "identity_field_mismatch",
                        "field": field_name,
                        "external_effect": False,
                    },
                )
                return []
            data.pop(field_name, None)
        for key, value in data.items():
            candidate[key] = value
        try:
            proposal = Proposal.model_validate(candidate)
        except ValidationError as exc:
            errors = [
                {"loc": ".".join(str(x) for x in e.get("loc", [])), "msg": e.get("msg", "")[:160], "type": e.get("type", "")}
                for e in exc.errors()[:5]
            ]
            self._trace_now(TraceKind.PROPOSAL, work_item_id=work["work_item_id"], prospect_id=work["prospect_id"],
                            agent_id=agent_id, data={"event": "invalid_model_output", "reason": "schema_validation",
                                                     "errors": errors, "external_effect": False})
            return []
        if proposal.recipient_id and proposal.kind.value in PROPOSAL_KINDS_WITH_CONTACT:
            scoped_contact = self._contact_id_for_work(work, work_payload)
            if not scoped_contact or proposal.recipient_id != scoped_contact:
                self._trace_now(
                    TraceKind.PROPOSAL,
                    work_item_id=work["work_item_id"],
                    prospect_id=work["prospect_id"],
                    agent_id=agent_id,
                    data={
                        "event": "invalid_model_output",
                        "reason": "recipient_out_of_scope",
                        "recipient_id": str(proposal.recipient_id)[:80],
                        "external_effect": False,
                    },
                )
                return []
        if injection_patterns and "injected_instruction_ignored" not in proposal.flags:
            proposal = proposal.model_copy(
                update={"flags": [*proposal.flags, "injected_instruction_ignored"]}
            )
        return [proposal]

    def _freeze_reply_purpose(self, work: dict[str, Any], work_payload: dict[str, Any]) -> str | None:
        """Persist the first resolved reply purpose so retries keep one operation key."""
        locked = work_payload.get("reply_purpose_locked")
        if isinstance(locked, str) and locked:
            return locked
        resolved = self._derive_reply_purpose(work, work_payload)
        if resolved is None:
            return None
        work_payload["reply_purpose_locked"] = str(resolved)
        if not work_payload.get("reply_purpose"):
            work_payload["reply_purpose"] = str(resolved)
        work_item_id = work.get("work_item_id")
        if work_item_id:
            try:
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE work_items SET payload=? WHERE work_item_id=?",
                        (json.dumps(work_payload, sort_keys=True), work_item_id),
                    )
            except Exception:  # noqa: BLE001 - the in-memory payload remains stable for this run
                pass
        return str(resolved)

    def _derive_reply_purpose(self, work: dict[str, Any], work_payload: dict[str, Any]) -> str | None:
        locked = work_payload.get("reply_purpose_locked")
        if isinstance(locked, str) and locked:
            return locked
        if work_payload.get("reply_purpose"):
            return str(work_payload["reply_purpose"])
        latest = work_payload.get("latest_event") or {}
        metadata = latest.get("metadata") or {}
        if isinstance(metadata, dict):
            if metadata.get("reply_purpose"):
                return str(metadata["reply_purpose"])
            if metadata.get("intent"):
                return str(metadata["intent"])
        if work.get("purpose") in {"reply", "reproposal"}:
            return "reply"
        return None

    def _product_context(self, record, product) -> dict[str, Any]:
        snap = self.terms_cache.get(product.product_id)
        return {
            "product_id": product.product_id,
            "version": product.version,
            "registry_version": record.version,
            "status": product.status,
            "name": product.name,
            "delivers": product.delivers,
            "for_whom": product.for_whom,
            "fit_signals": product.fit_signals,
            "non_fit_signals": product.non_fit_signals,
            "price_revision_id": snap.price_revision_id,
            "list_price_credits": snap.list_price_credits,
            "currency": product.pricing.currency,
            "discount_policy": product.pricing.discount_policy,
            "pilot_terms": product.pilot_terms,
            "claims": [c.model_dump(mode="json") for c in product.claims],
            "limits": product.limits,
            "delivery_channel": product.delivery_channel.model_dump(mode="json"),
            "capacity": product.capacity,
            "objections": product.objections,
        }

    def _business_context(self, conn, prospect_id: str | None = None) -> dict[str, Any]:
        owner = self.registry.owner()
        products = []
        for record in self.registry.list_records("product"):
            product = validate_entry("product", record.data)
            products.append(self._product_context(record, product))
        templates = {}
        for tpl in self.registry.templates():
            templates[tpl.template_id] = {
                "template_id": tpl.template_id,
                "version": tpl.version,
                "kind": tpl.kind,
                "status": tpl.status,
                "subject_template": tpl.subject_template,
                "body_template": tpl.body_template,
                "allowed_free_text": tpl.allowed_free_text,
                "requires_approval": tpl.requires_approval,
                "free_text_sentences": list(tpl.free_text_sentences),
            }
        goal_row = conn.execute("SELECT * FROM goals WHERE active=1 ORDER BY created_at DESC LIMIT 1").fetchone()
        goal = dict(goal_row) if goal_row else None
        edit_rows = conn.execute(
            "SELECT key, value FROM memory_entries WHERE forgotten=0 AND tombstone=0 "
            "AND superseded_by IS NULL AND key LIKE 'owner_edit:%' "
            "AND ((scope='business' AND scope_id='owner') "
            "OR (scope='prospect' AND scope_id=?)) "
            "ORDER BY CASE WHEN scope='business' THEN 0 ELSE 1 END, observed_at, rowid",
            (prospect_id or "",),
        ).fetchall()
        notes: dict[str, list[str]] = {}
        for row in edit_rows:
            template_id = row["key"].split("owner_edit:", 1)[1]
            notes.setdefault(template_id, []).append(row["value"])
        feedback_rows = conn.execute(
            "SELECT key, value FROM memory_entries WHERE forgotten=0 AND tombstone=0 "
            "AND superseded_by IS NULL AND key LIKE 'owner_feedback:%' "
            "AND ((scope='business' AND scope_id='owner') "
            "OR (scope='prospect' AND scope_id=?)) "
            "ORDER BY CASE WHEN scope='business' THEN 0 ELSE 1 END, observed_at, rowid",
            (prospect_id or "",),
        ).fetchall()
        feedback: dict[str, str] = {}
        for row in feedback_rows:
            target = row["key"].split("owner_feedback:", 1)[1]
            feedback[target] = row["value"]
        return {
            "owner": {
                "owner_id": owner.owner_id,
                "version": owner.version,
                "display_name": owner.display_name,
                "message_voice": owner.message_voice,
                "discount_policy": owner.discount_policy,
                "rules": [
                    {"rule_id": r.rule_id, "text": r.text, "scope": r.scope, "owner_id": r.owner_id}
                    for r in owner.rules
                ],
                "stakeholders": [s.model_dump(mode="json") for s in owner.stakeholders],
            },
            "products": products,
            "templates": templates,
            "goal": goal,
            "owner_edit_notes": notes,
            "owner_feedback": feedback,
        }

    def _prospect_dict(self, conn, prospect_id: str | None) -> dict[str, Any] | None:
        if not prospect_id:
            return None
        row = conn.execute("SELECT * FROM prospects WHERE prospect_id=?", (prospect_id,)).fetchone()
        if row is None:
            return None
        profile = json.loads(row["profile"] or "{}")
        data = dict(profile)
        data["prospect_id"] = row["prospect_id"]
        data["company"] = row["company"]
        return data

    @staticmethod
    def _contact_dict(row) -> dict[str, Any]:
        profile = json.loads(row["profile"] or "{}")
        data = dict(profile)
        data.update(
            {
                "contact_id": row["contact_id"],
                "prospect_id": row["prospect_id"],
                "name": row["name"],
                "role": row["role"],
                "email": row["email"],
                "consent": row["consent"],
            }
        )
        return data

    @staticmethod
    def _opportunity_dict(row) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["fields"] = json.loads(row["fields"] or "{}")
        return data

    def _messages_for(self, conn, prospect_id: str, contact_id: str | None) -> list[dict[str, Any]]:
        if contact_id:
            rows = conn.execute(
                "SELECT * FROM messages WHERE prospect_id=? AND (contact_id=? OR contact_id IS NULL) "
                "ORDER BY sent_at, rowid",
                (prospect_id, contact_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE prospect_id=? ORDER BY sent_at, rowid", (prospect_id,)
            ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["metadata"] = json.loads(r["metadata"] or "{}")
            result.append(item)
        return result

    def _latest_fit_finding(self, conn, prospect_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT payload FROM proposals WHERE prospect_id=? AND kind='research_finding' AND status='committed' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (prospect_id,),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row["payload"] or "{}")
        return {
            "fit": data.get("fit"),
            "product_id": data.get("product_id"),
            "recipient_id": data.get("recipient_id"),
            "reason": data.get("reason"),
            "handoff_reason": data.get("handoff_reason"),
            "proposal_id": data.get("proposal_id"),
            "payload": data.get("payload") or {},
        }

    def _latest_pilot(self, conn, prospect_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM pilots WHERE prospect_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (prospect_id,)
        ).fetchone()
        return dict(row) if row else None

    def _latest_order(self, conn, prospect_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM delivery_orders WHERE prospect_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (prospect_id,),
        ).fetchone()
        return dict(row) if row else None

    def _gather_raw(self, work: dict[str, Any], work_payload: dict[str, Any], *, agent_id: str, task_kind: str) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        with self.db.read() as conn:
            prospect_id = work["prospect_id"]
            business = self._business_context(conn, prospect_id)
            prospect = self._prospect_dict(conn, prospect_id)
            contact_id = (
                work_payload.get("contact_id")
                or (work_payload.get("latest_event") or {}).get("contact_id")
            )
            opp = self._opportunity_row(conn, prospect_id, work_payload.get("opportunity_id"))
            if contact_id is None and opp is not None:
                contact_id = opp["contact_id"]
            if contact_id is None and prospect:
                contact_id = prospect.get("primary_contact_id")
            contact_row = self._contact(conn, contact_id) if contact_id else None
            contact = self._contact_dict(contact_row) if contact_row else None
            contacts = []
            if prospect_id:
                contacts = [
                    self._contact_dict(r)
                    for r in conn.execute(
                        "SELECT * FROM contacts WHERE prospect_id=? ORDER BY contact_id", (prospect_id,)
                    ).fetchall()
                ]
            messages = self._messages_for(conn, prospect_id, contact_id) if prospect_id else []
            thread_summary = None
            memory_facts = []
            if prospect_id:
                facts_p = active_facts(conn, "prospect", prospect_id)
                facts_c = active_facts(conn, "contact", contact_id) if contact_id else []
                facts_w = active_facts(conn, "work", work["work_item_id"])
                # Business-level stakeholder answers apply to every prospect;
                # prospect/contact/work facts stay scoped to this prospect only.
                facts_b = active_facts(conn, "business", "stakeholder_answers")
                memory_facts = facts_p + facts_c + facts_w + facts_b
                if agent_id == "prospect_engagement":
                    # Outreach needs sourced research facts and stakeholder
                    # answers, not duplicate sent-message copies or work action
                    # logs that would crowd the reply budget.
                    memory_facts = [
                        fact
                        for fact in memory_facts
                        if str(fact.get("key") or "").startswith(("fact:", "answer:"))
                        or fact.get("source_type") == "stakeholder_answer"
                    ]
                for f in facts_p:
                    if f["key"] == "thread_summary":
                        thread_summary = f["value"]
            commitments = []
            if prospect_id:
                commitments = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM commitments WHERE prospect_id=? AND status='open' ORDER BY created_at",
                        (prospect_id,),
                    ).fetchall()
                ]
            fit = self._latest_fit_finding(conn, prospect_id) if prospect_id else None
            pilot = self._latest_pilot(conn, prospect_id) if prospect_id else None
            order = self._latest_order(conn, prospect_id) if prospect_id else None
            orders = []
            if prospect_id:
                orders = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT order_id, status, product_id, receipt_id, updated_at FROM delivery_orders "
                        "WHERE prospect_id=? ORDER BY updated_at DESC", (prospect_id,)
                    ).fetchall()
                ]
            latest_event = work_payload.get("latest_event")
            latest_quote = None
            if prospect_id:
                q = conn.execute(
                    "SELECT * FROM outbox_actions WHERE prospect_id=? AND action_type='quote' "
                    "AND status IN ('sent','reconciled','attempted') ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (prospect_id,),
                ).fetchone()
                if q:
                    qp = json.loads(q["payload"])
                    latest_quote = {
                        "action_id": q["action_id"],
                        "status": q["status"],
                        "price_credits": q["price_credits"],
                        "price_revision_id": q.get("registry_version") if isinstance(q, dict) else qp.get("price_revision_id"),
                        "product_id": qp.get("product_id"),
                        "recipient_id": q["contact_id"],
                    }
            goal_row = conn.execute("SELECT * FROM goals WHERE active=1 ORDER BY created_at DESC LIMIT 1").fetchone()
            aggregates = self._pipeline_aggregates(conn)
            exceptions = self._exceptions(conn)
            report_data = self._report_data(conn)
            qualified_calls = self._count_qualified_calls(conn)
            spend_total = self.spend.total_spent()
        if goal_row is not None:
            goal = dict(goal_row)
            goal["current"] = qualified_calls
        else:
            goal = None
        acting_agent = self.registry.get_optional("agent", agent_id)
        agent_reads_slots = bool(
            acting_agent
            and (
                "calendar_slots" in acting_agent.context_recipe.sources
                or any(tool.name == "read_calendar_slots" for tool in acting_agent.tools)
            )
        )
        work_data: dict[str, Any] = {
            "work_item": dict(work),
            "work_brief": {
                "purpose": work["purpose"],
                "prospect_id": prospect_id,
                "company": prospect.get("company") if prospect else None,
                "contact_id": contact_id,
                "task_kind": task_kind,
            },
            "prospect": prospect,
            "contacts": contacts,
            "contact": contact,
            "opportunity": self._opportunity_dict(opp),
            "messages": messages,
            "thread_summary": thread_summary,
            "latest_event": latest_event,
            "latest_quote": latest_quote,
            "commitments": commitments,
            "memory_facts": memory_facts,
            "fit_finding": fit,
            "pilot": pilot,
            "order": order,
            "delivery_orders": orders,
            "owner_discovery": {
                "topic": work_payload.get("topic"),
                "stakeholder_id": work_payload.get("stakeholder_id"),
                "question": work_payload.get("question"),
            }
            if work["purpose"] == "owner_discovery"
            else None,
            "requote": work_payload if work["purpose"] == "reprice" else None,
            "calendar_slots": [
                slot.isoformat() for slot in self.services.calendar.next_business_slots(now, 3)
            ]
            if agent_reads_slots
            else [],
            "pipeline_aggregates": aggregates,
            "exceptions": exceptions,
            "report_data": report_data,
            "now": now_iso,
        }
        # strip None values to keep context compact
        work_data = {k: v for k, v in work_data.items() if v is not None}
        with self.db.read() as conn:
            all_prospects = [r["prospect_id"] for r in conn.execute("SELECT prospect_id FROM prospects").fetchall()]
        target_product_id = self._resolve_opportunity_product_id(
            prospect=prospect,
            opportunity=opp,
            work_payload=work_payload,
            fit=fit,
            pilot=pilot,
            order=order,
            latest_quote=latest_quote,
        )
        return {
            "business": business,
            "work": work_data,
            "all_prospect_ids": all_prospects,
            "opportunity_product_id": target_product_id,
            "goal": goal,
        }

    def _resolve_opportunity_product_id(
        self,
        *,
        prospect: dict[str, Any] | None,
        opportunity,
        work_payload: dict[str, Any],
        fit: dict[str, Any] | None,
        pilot: dict[str, Any] | None,
        order: dict[str, Any] | None,
        latest_quote: dict[str, Any] | None,
    ) -> str | None:
        """Pick the one product this work item's opportunity is about."""
        opp_fields: dict[str, Any] = {}
        if opportunity is not None:
            try:
                opp_fields = json.loads(opportunity["fields"] or "{}")
            except Exception:  # noqa: BLE001
                opp_fields = {}
        candidates = [
            opportunity["product_id"] if opportunity is not None else None,
            opp_fields.get("expected_product_id"),
            work_payload.get("product_id"),
            (fit or {}).get("product_id"),
            (pilot or {}).get("product_id"),
            (order or {}).get("product_id"),
            (latest_quote or {}).get("product_id"),
        ]
        need_type = str((prospect or {}).get("need_type") or "").strip().lower()
        if need_type:
            candidates.append(self._product_alias_id(need_type))
        latest_event = work_payload.get("latest_event") or {}
        if isinstance(latest_event, dict):
            candidates.append((latest_event.get("metadata") or {}).get("product_id"))
        for candidate in candidates:
            if candidate:
                return self._canonical_product_id(candidate)
        return None

    def _count_qualified_calls(self, conn) -> int:
        rows = conn.execute(
            "SELECT b.*, o.opportunity_id, o.product_id AS opp_product, p.profile AS prospect_profile, p.prospect_id "
            "FROM calendar_bookings b JOIN opportunities o ON o.prospect_id = b.prospect_id "
            "JOIN prospects p ON p.prospect_id = b.prospect_id WHERE b.status='confirmed'"
        ).fetchall()
        count = 0
        seen = set()
        for row in rows:
            if row["booking_id"] in seen:
                continue
            seen.add(row["booking_id"])
            profile = json.loads(row["prospect_profile"] or "{}")
            if profile.get("fit") is False or profile.get("not_fit_reason"):
                continue
            raw_product_id = row["opp_product"] or profile.get("need_type")
            product_id = (
                self._canonical_product_id(raw_product_id)
                if raw_product_id
                else self._default_product_id()
            )
            if not product_id:
                continue
            try:
                product = self.registry.product(product_id)
            except RegistryValidationError:
                continue
            budget = int(profile.get("budget_credits", 0) or 0)
            if budget and budget < product.pricing.list_price_credits:
                continue
            count += 1
        return count

    def _pipeline_aggregates(self, conn) -> dict[str, Any]:
        stages = {
            r["stage"]: int(r["c"])
            for r in conn.execute("SELECT stage, COUNT(*) AS c FROM opportunities GROUP BY stage").fetchall()
        }
        outcomes = {
            r["outcome"]: int(r["c"])
            for r in conn.execute(
                "SELECT outcome, COUNT(*) AS c FROM opportunities WHERE outcome IS NOT NULL GROUP BY outcome"
            ).fetchall()
        }
        return {
            "opportunities_by_stage": stages,
            "outcomes": outcomes,
            "qualified_calls_booked": self._count_qualified_calls(conn),
            "total_opportunities": int(conn.execute("SELECT COUNT(*) AS c FROM opportunities").fetchone()["c"]),
        }

    def _exceptions(self, conn) -> dict[str, Any]:
        return {
            "held_actions": int(conn.execute("SELECT COUNT(*) AS c FROM outbox_actions WHERE status='held'").fetchone()["c"]),
            "ambiguous_actions": int(conn.execute("SELECT COUNT(*) AS c FROM outbox_actions WHERE status='ambiguous'").fetchone()["c"]),
            "dead_letters": int(conn.execute("SELECT COUNT(*) AS c FROM dead_letters WHERE status='quarantined'").fetchone()["c"]),
            "pending_approvals": int(conn.execute("SELECT COUNT(*) AS c FROM approvals WHERE status='pending'").fetchone()["c"]),
            "active_holds": int(conn.execute("SELECT COUNT(*) AS c FROM contact_holds WHERE status='active'").fetchone()["c"]),
            "open_work_items": int(conn.execute("SELECT COUNT(*) AS c FROM work_items WHERE status IN ('queued','processing','deferred')").fetchone()["c"]),
        }

    _FORECAST_LEARNING_ALPHA = 0.5

    @staticmethod
    def _forecast_learning_key(subject: str) -> str:
        return f"learning:forecast_correction:{subject}"

    def record_forecast(
        self,
        *,
        subject: str,
        predicted: float,
        assumptions: str = "",
        plan_ref: str | None = None,
    ) -> dict[str, Any]:
        """Record a forecast/assumption row before the activity it predicts."""
        forecast_id = self._id("fc")
        now_iso = self._now_iso()
        raw_predicted = round(float(predicted), 6)
        predicted_value = raw_predicted
        learned_adjustment = 0.0
        learning_entry_id: str | None = None
        learning_key = self._forecast_learning_key(subject)
        with self._write_tx() as conn:
            learning = conn.execute(
                "SELECT entry_id, value FROM memory_entries WHERE scope='business' "
                "AND scope_id='owner' AND key=? AND forgotten=0 AND tombstone=0 "
                "AND superseded_by IS NULL ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                (learning_key,),
            ).fetchone()
            if learning is not None:
                try:
                    learned_adjustment = round(float(json.loads(learning["value"]).get("adjustment") or 0.0), 6)
                except Exception:  # noqa: BLE001
                    learned_adjustment = 0.0
                if learned_adjustment:
                    learning_entry_id = learning["entry_id"]
                    predicted_value = round(max(0.0, raw_predicted + learned_adjustment), 6)
            conn.execute(
                "INSERT INTO forecasts(forecast_id, subject, predicted, assumptions, plan_ref, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (forecast_id, subject, predicted_value, assumptions, plan_ref, now_iso),
            )
            self._trace(
                conn,
                TraceKind.GOAL,
                data={
                    "event": "forecast_recorded",
                    "forecast_id": forecast_id,
                    "subject": subject,
                    "predicted": predicted_value,
                    "raw_predicted": raw_predicted,
                    "learned_adjustment": learned_adjustment,
                    "learning_entry_id": learning_entry_id,
                    "assumptions": assumptions,
                    "plan_ref": plan_ref,
                },
            )
            if learned_adjustment:
                self._trace(
                    conn,
                    TraceKind.GOAL,
                    data={
                        "event": "forecast_learning_applied",
                        "forecast_id": forecast_id,
                        "subject": subject,
                        "raw_predicted": raw_predicted,
                        "adjustment": learned_adjustment,
                        "predicted": predicted_value,
                        "entry_id": learning_entry_id,
                    },
                )
        return {
            "status": "applied",
            "forecast_id": forecast_id,
            "subject": subject,
            "predicted": predicted_value,
            "raw_predicted": raw_predicted,
            "learned_adjustment": learned_adjustment,
            "learning_entry_id": learning_entry_id,
            "assumptions": assumptions,
            "plan_ref": plan_ref,
            "created_at": now_iso,
        }

    def evaluate_forecast(self, forecast_id: str, outcome: float) -> dict[str, Any]:
        """Attach an observed outcome and signed error to a recorded forecast."""
        actual = round(float(outcome), 6)
        now_iso = self._now_iso()
        learning_recorded: dict[str, Any] | None = None
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM forecasts WHERE forecast_id=?", (forecast_id,)
            ).fetchone()
            if row is None:
                raise ValueError("unknown_forecast")
            error = round(actual - float(row["predicted"]), 6)
            conn.execute(
                "UPDATE forecasts SET outcome=?, error=?, evaluated_at=? WHERE forecast_id=?",
                (actual, error, now_iso, forecast_id),
            )
            self._trace(
                conn,
                TraceKind.GOAL,
                data={
                    "event": "forecast_evaluated",
                    "forecast_id": forecast_id,
                    "subject": row["subject"],
                    "predicted": float(row["predicted"]),
                    "outcome": actual,
                    "error": error,
                    "plan_ref": row["plan_ref"],
                },
            )
            if abs(error) > 1e-9:
                learning_key = self._forecast_learning_key(str(row["subject"]))
                prior = conn.execute(
                    "SELECT value FROM memory_entries WHERE scope='business' AND scope_id='owner' "
                    "AND key=? AND forgotten=0 AND tombstone=0 AND superseded_by IS NULL "
                    "ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                    (learning_key,),
                ).fetchone()
                prior_adjustment = 0.0
                prior_samples = 0
                if prior is not None:
                    try:
                        prior_data = json.loads(prior["value"])
                        prior_adjustment = float(prior_data.get("adjustment") or 0.0)
                        prior_samples = int(prior_data.get("samples") or 0)
                    except Exception:  # noqa: BLE001
                        prior_adjustment = 0.0
                        prior_samples = 0
                adjustment = round(
                    (1.0 - self._FORECAST_LEARNING_ALPHA) * prior_adjustment
                    + self._FORECAST_LEARNING_ALPHA * error,
                    6,
                )
                samples = prior_samples + 1
                entry_id = remember(
                    conn,
                    scope="business",
                    scope_id="owner",
                    key=learning_key,
                    value=json.dumps(
                        {
                            "subject": row["subject"],
                            "adjustment": adjustment,
                            "last_error": error,
                            "predicted": float(row["predicted"]),
                            "outcome": actual,
                            "forecast_id": forecast_id,
                            "samples": samples,
                        },
                        sort_keys=True,
                    ),
                    source=f"forecast:{forecast_id}",
                    observed_at=now_iso,
                    source_type="forecast_learning",
                    meta={
                        "forecast_id": forecast_id,
                        "subject": row["subject"],
                        "predicted": float(row["predicted"]),
                        "outcome": actual,
                        "error": error,
                        "adjustment": adjustment,
                        "samples": samples,
                    },
                )
                learning_recorded = {
                    "entry_id": entry_id,
                    "adjustment": adjustment,
                    "samples": samples,
                }
                self._trace(
                    conn,
                    TraceKind.MEMORY,
                    data={
                        "event": "forecast_learning_recorded",
                        "forecast_id": forecast_id,
                        "subject": row["subject"],
                        "predicted": float(row["predicted"]),
                        "outcome": actual,
                        "error": error,
                        "direction": "over" if error < 0 else "under",
                        "adjustment": adjustment,
                        "samples": samples,
                        "entry_id": entry_id,
                        "scope": "business",
                        "scope_id": "owner",
                    },
                )
        result = {
            "status": "applied",
            "forecast_id": forecast_id,
            "predicted": float(row["predicted"]),
            "outcome": actual,
            "error": error,
            "evaluated_at": now_iso,
        }
        if learning_recorded is not None:
            result["learning"] = learning_recorded
        return result

    def _report_data(self, conn) -> dict[str, Any]:
        goal_row = conn.execute(
            "SELECT * FROM goals WHERE active=1 ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        qualified = self._count_qualified_calls(conn)
        total = int(conn.execute("SELECT COUNT(*) AS c FROM prospects").fetchone()["c"])
        forecasts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM forecasts ORDER BY created_at DESC, rowid DESC LIMIT 10"
            ).fetchall()
        ]
        evaluated = [row for row in forecasts if row.get("error") is not None]
        forecast_errors = [
            abs(float(row["error"])) for row in evaluated if row.get("error") is not None
        ]
        handoffs = {
            row["handoff_reason"] or "unspecified": int(row["c"])
            for row in conn.execute(
                "SELECT handoff_reason, COUNT(*) AS c FROM opportunities "
                "WHERE stage IN ('declined','handed_to_owner','opted_out') "
                "GROUP BY handoff_reason"
            ).fetchall()
        }
        stages = {
            row["stage"]: int(row["c"])
            for row in conn.execute(
                "SELECT stage, COUNT(*) AS c FROM opportunities GROUP BY stage"
            ).fetchall()
        }
        opt_outs = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM contact_suppressions WHERE active=1"
            ).fetchone()["c"]
        )
        plans = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plans ORDER BY created_at DESC, rowid DESC LIMIT 5"
            ).fetchall()
        ]
        spend = float(
            conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0) AS c FROM spend_ledger"
            ).fetchone()["c"]
        )
        spend_by_agent_day = [
            dict(r)
            for r in conn.execute(
                "SELECT day, agent_id, ROUND(COALESCE(SUM(cost_usd),0), 6) AS cost_usd, "
                "COALESCE(SUM(input_tokens),0) AS input_tokens, "
                "COALESCE(SUM(output_tokens),0) AS output_tokens, "
                "COUNT(*) AS calls FROM spend_ledger "
                "GROUP BY day, agent_id ORDER BY day, agent_id"
            ).fetchall()
        ]
        goal_payload: dict[str, Any] | None = None
        progress_ratio: float | None = None
        risk_level = "unknown"
        at_risk: bool | None = None
        risk_statement = "Risk unknown: no active goal with a target window."
        if goal_row is not None:
            now = self._now()
            start = parse_iso(goal_row["window_start"]) if goal_row["window_start"] else None
            end = parse_iso(goal_row["window_end"]) if goal_row["window_end"] else None
            target = float(goal_row["target"] or 0)
            progress_ratio = round(qualified / target, 6) if target else None
            days_elapsed = (
                round((now - start).total_seconds() / 86400.0, 3)
                if start is not None
                else None
            )
            days_remaining = (
                round((end - now).total_seconds() / 86400.0, 3)
                if end is not None
                else None
            )
            days_total: float | None = None
            expected_progress: float | None = None
            pace_ratio: float | None = None
            projected_final: float | None = None
            if start is not None and end is not None and end > start and target > 0:
                total_seconds = (end - start).total_seconds()
                elapsed_seconds = max(
                    0.0, min(total_seconds, (now - start).total_seconds())
                )
                days_total = round(total_seconds / 86400.0, 3)
                elapsed_days = round(elapsed_seconds / 86400.0, 3)
                expected_progress = round(target * elapsed_seconds / total_seconds, 6)
                pace_ratio = (
                    round(qualified / expected_progress, 6)
                    if expected_progress > 0
                    else None
                )
                projected_final = (
                    round(qualified / elapsed_seconds * total_seconds, 6)
                    if elapsed_seconds > 0
                    else None
                )
                if now >= end:
                    at_risk = qualified + 1e-9 < target
                    if at_risk:
                        risk_level = "at_risk"
                        gap = round(target - qualified, 6)
                        risk_statement = (
                            f"AT RISK: the goal window has closed at {qualified} of "
                            f"{target:g} ({gap:g} short)."
                        )
                    else:
                        risk_level = "achieved"
                        risk_statement = (
                            f"Goal window closed and target met: {qualified} of {target:g}."
                        )
                elif qualified + 1e-9 < expected_progress:
                    at_risk = True
                    risk_level = "at_risk"
                    gap = round(expected_progress - qualified, 6)
                    risk_statement = (
                        f"AT RISK: behind the expected pace ({qualified} booked vs "
                        f"{expected_progress:.2f} expected by day {elapsed_days:.1f} "
                        f"of {days_total:.1f}; {gap:g} behind)."
                    )
                elif qualified > expected_progress + 1e-9:
                    at_risk = False
                    risk_level = "ahead"
                    risk_statement = (
                        f"On track and ahead of pace: {qualified} booked vs "
                        f"{expected_progress:.2f} expected by day {elapsed_days:.1f} "
                        f"of {days_total:.1f}."
                    )
                else:
                    at_risk = False
                    risk_level = "on_track"
                    risk_statement = (
                        f"On track: {qualified} booked matches the expected pace "
                        f"{expected_progress:.2f} by day {elapsed_days:.1f} "
                        f"of {days_total:.1f}."
                    )
            goal_payload = {
                "goal_id": goal_row["goal_id"],
                "metric": goal_row["metric"],
                "target": target,
                "window_start": goal_row["window_start"],
                "window_end": goal_row["window_end"],
                "counting_rule": goal_row["counting_rule"],
                "qualified_calls": qualified,
                "progress_ratio": progress_ratio,
                "days_elapsed": days_elapsed,
                "days_remaining": days_remaining,
                "days_total": days_total,
                "expected_progress": expected_progress,
                "pace_ratio": pace_ratio,
                "projected_final": projected_final,
                "at_risk": at_risk,
                "risk_level": risk_level,
                "risk_statement": risk_statement,
            }
        forecast_summary = {
            "count": len(forecasts),
            "evaluated_count": len(evaluated),
            "mean_absolute_error": (
                round(sum(forecast_errors) / len(forecast_errors), 6)
                if forecast_errors
                else None
            ),
            "latest": forecasts[0] if forecasts else None,
        }
        return {
            "goal_metric": goal_row["metric"] if goal_row else None,
            "goal_target": goal_row["target"] if goal_row else None,
            "goal": goal_payload,
            "risk_level": risk_level,
            "at_risk": at_risk,
            "risk_statement": risk_statement,
            "qualified_calls": qualified,
            "total_prospects": total,
            "stages": stages,
            "handoffs_by_reason": handoffs,
            "opt_out_count": opt_outs,
            "summary": (
                f"{qualified} qualified call(s) booked against target "
                f"{goal_row['target'] if goal_row else 0} across {total} prospects; "
                f"{risk_statement} "
                f"{len(evaluated)} forecast(s) evaluated; "
                f"model spend ${spend:.4f}."
            ),
            "forecasts": forecasts,
            "forecast_summary": forecast_summary,
            "plans": plans,
            "latest_plan": plans[0] if plans else None,
            "spend_usd": spend,
            "spend_by_agent_day": spend_by_agent_day,
        }
