"""Operator runtime service: durable ingress, scoped agents, policy, outbox, recovery."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..adapters.fakes import FakeServices
from ..config import Settings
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
from ..contracts.events import (
    ActivateCandidateCommand,
    AdjustPlanCommand,
    ApproveActionCommand,
    ApproveTemplateCommand,
    EditDraftCommand,
    ForgetSubjectCommand,
    InboundEvent,
    RejectApprovalCommand,
    RejectDraftCommand,
    ReplaceFactCommand,
    ResumeCommand,
    SetGoalCommand,
    StakeholderAnswerCommand,
    StopCommand,
    UpdatePriceCommand,
    UpdateRuleCommand,
    RedriveDeadLetterCommand,
)
from ..contracts.model import ModelTask
from ..contracts.registry import InstructionTemplate, OwnerEntry, OwnerGoal, OwnerRule, SpendLimits
from ..core.auth import FakeAuthProvider, Principal, UnauthorizedError
from ..core.injection import detect_injection
from ..core.follow_up_limits import effective_follow_up_limits
from ..core.memory_ops import active_facts, forget_in_transaction, new_id as mem_new_id, remember, scrub_files
from ..core.policy import GateInput, ReleaseInput, evaluate_gate, recheck_release
from ..core.render import ClaimBlocked, payload_hash, render_message, validate_free_text_claims
from ..core.spend import SpendLedger, SpendLimitExceeded
from ..core.terms import TermsCache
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
from ..telemetry import Telemetry
from .dispatch import DispatchMixin
from .heartbeat import HeartbeatMixin

# Re-exported shared definitions for existing `worker.service` imports.
from .common import (
    AMBIGUOUS_OPTOUT_RE,
    CommandRejected,
    EXPLICIT_OPTOUT_RE,
    FencedRun,
    MODEL_PROVIDER_BLOCKED_RETRY_SECONDS,
    MODEL_RETRY_DELAY_SECONDS,
    PROPOSAL_KINDS_WITH_CONTACT,
    REJECTED_REPLY_MAX_RETRIES,
    REJECTED_REPLY_TERMINAL_REASONS,
    TOOL_KIND_KEYWORDS,
    WorkDeferred,
    WorkItemInvalid,
    _is_ambiguous_opt_out,
    _is_explicit_opt_out,
    opp_id_from_work,
)
from .intake import IntakeMixin
from .commands import OwnerCommandsMixin
from .execution import ExecutionMixin
from .proposals import ProposalCommitMixin
from .outbox import OutboxMixin


class OperatorService(
    IntakeMixin,
    OwnerCommandsMixin,
    ExecutionMixin,
    ProposalCommitMixin,
    OutboxMixin,
    DispatchMixin,
    HeartbeatMixin,
):
    def __init__(
        self,
        *,
        db: Database,
        services: FakeServices,
        model,
        settings: Settings | None = None,
        registry: RegistryStore | None = None,
        auth: FakeAuthProvider | None = None,
        faults: set[str] | None = None,
        routing: str = "direct",
        auto_migrate: bool = True,
        wall_clock=None,
    ) -> None:
        self.db = db
        self._pending_observations: list[dict[str, Any]] = []
        self._observation_lock = threading.RLock()
        self.services = services
        self.clock = services.clock
        self.wall_clock = wall_clock
        self.model = model
        self.settings = settings or Settings()
        self.faults: set[str] = set(faults or [])
        self.routing = routing  # "direct" (routine replies to Engagement) or "lead"
        if auto_migrate:
            self.db.migrate()
        self._ensure_schema_extensions()
        self.registry = registry or RegistryStore(db, self.clock)
        self.registry.seed_defaults()
        self.auth = auth or FakeAuthProvider(
            self.settings.owner_token, self.settings.stakeholder_token, self.settings.source_token
        )
        owner = self.registry.owner()
        self.spend = SpendLedger(
            self.db,
            self.clock,
            limits=self._configured_spend_limits(owner),
            input_usd_per_1k=self.settings.model_input_usd_per_1k,
            output_usd_per_1k=self.settings.model_output_usd_per_1k,
        )
        self.terms_cache = TermsCache(self.clock, self.registry, ttl_minutes=90)
        self.assembler = ContextAssembler(self.db, self.registry, self.clock)
        self.scrub_roots: list[Path] = [self.settings.artifact_dir]
        self._lock = threading.RLock()
        self._flow_trace_cache: dict[str, str] = {}
        self.telemetry = Telemetry(self.settings)
        self.agent_runtime = DeepAgentsRuntime(
            model=model,
            telemetry=self.telemetry,
            checkpoint_path=checkpoint_path_for(self.settings.db_path, self.settings.artifact_dir),
            record_tool=self._record_tool_event,
            clock=self.clock,
        )
        self.runtime = self.agent_runtime
        self._ensure_control()
        self._seed_goal_from_registry()
        self.recover_calls = 0

    def close(self) -> None:
        if hasattr(self, "telemetry"):
            try:
                self._drain_pending_observations()
            except Exception:
                pass
        try:
            self.telemetry.close()
        except Exception:
            pass

    def _ensure_schema_extensions(self) -> None:
        """Add Phase 3 tables/columns without changing the Phase 1 migration version."""
        try:
            with self.db.transaction() as conn:
                cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(attempts)").fetchall()
                }
                if "control_version" not in cols:
                    conn.execute(
                        "ALTER TABLE attempts ADD COLUMN control_version INTEGER NOT NULL DEFAULT 0"
                    )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS redaction_jobs("
                    "job_id TEXT PRIMARY KEY, command_id TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, "
                    "scope_id TEXT NOT NULL, terms TEXT NOT NULL, work_ids TEXT NOT NULL, flow_ids TEXT NOT NULL, "
                    "status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, "
                    "result TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS spend_reservation_wall("
                    "reservation_id TEXT PRIMARY KEY, wall_reserved_at REAL NOT NULL, run_id TEXT)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS session_brief_applications("
                    "run_id TEXT PRIMARY KEY, applied_at TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}')"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS approval_requests("
                    "approval_id TEXT PRIMARY KEY, action_id TEXT NOT NULL, target_action_type TEXT, "
                    "request_key TEXT NOT NULL UNIQUE, operation_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, "
                    "payload_hash TEXT, status TEXT NOT NULL DEFAULT 'eligible', provider_ref TEXT, "
                    "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, created_at TEXT NOT NULL, "
                    "updated_at TEXT NOT NULL, sent_at TEXT)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS injection_flags("
                    "scope_key TEXT PRIMARY KEY, contact_id TEXT, thread_id TEXT, prospect_id TEXT, "
                    "patterns TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS market_clock("
                    "id INTEGER PRIMARY KEY CHECK(id=1), now TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
        except Exception:
            pass

    def _queue_observation(self, **observation: Any) -> None:
        with self._observation_lock:
            self._pending_observations.append(observation)

    def _drain_pending_observations(self) -> None:
        if not hasattr(self, "telemetry"):
            return
        with self._observation_lock:
            pending = self._pending_observations
            self._pending_observations = []
        for observation in pending:
            try:
                self.telemetry.record_observation(**observation)
            except Exception:
                pass

    @contextmanager
    def _write_tx(self):
        """SQLite write transaction whose queued telemetry drains only after commit."""
        committed = False
        try:
            with self.db.transaction() as conn:
                yield conn
            committed = True
        finally:
            if committed:
                self._drain_pending_observations()

    @staticmethod
    def _id(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:12]}"

    def _now(self) -> datetime:
        return self.clock.now()

    def _now_iso(self) -> str:
        return iso(self.clock.now())

    def _wall_now(self) -> float:
        wall_clock = getattr(self, "wall_clock", None) or time.time
        try:
            return float(wall_clock())
        except Exception:
            return time.time()

    def _wall_iso_after(self, seconds: float) -> str:
        return iso(datetime.fromtimestamp(self._wall_now() + float(seconds), tz=timezone.utc))

    def _persist_market_clock(self, now: datetime) -> None:
        """Persist the latest world-supplied market time across restarts."""
        try:
            value = iso(now)
            with self.db.read() as conn:
                row = conn.execute("SELECT now FROM market_clock WHERE id=1").fetchone()
                if row is not None:
                    try:
                        existing = parse_iso(row["now"])
                    except Exception:  # noqa: BLE001
                        existing = None
                    if existing is not None and existing >= now:
                        return
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO market_clock(id, now, updated_at) VALUES(1, ?, ?)",
                    (value, value),
                )
        except Exception:  # noqa: BLE001 - persistence must not break delivery
            pass

    def restore_market_clock(self) -> datetime | None:
        """Restore the persisted market clock, never moving past stored world time.

        Falls back to the newest session or delivered-event ``virtual_now`` so
        databases written before the clock table existed still restart at the
        last observed market time instead of wall-clock time.
        """
        candidates: list[datetime] = []
        try:
            row = self.db.fetch_one("SELECT now FROM market_clock WHERE id=1")
            if row is not None:
                parsed = parse_iso(row["now"])
                if parsed is not None:
                    candidates.append(parsed)
        except Exception:  # noqa: BLE001
            pass
        for sql in (
            "SELECT virtual_now FROM simhours_sessions WHERE virtual_now IS NOT NULL "
            "ORDER BY created_at DESC, rowid DESC LIMIT 50",
            "SELECT virtual_now FROM simhours_delivered_events WHERE virtual_now IS NOT NULL "
            "ORDER BY created_at DESC, rowid DESC LIMIT 100",
        ):
            try:
                for row in self.db.fetch_all(sql):
                    parsed = parse_iso(row["virtual_now"])
                    if parsed is not None:
                        candidates.append(parsed)
            except Exception:  # noqa: BLE001
                pass
        if not candidates:
            return None
        persisted = max(candidates)
        clock = self.clock
        try:
            if hasattr(clock, "restore"):
                clock.restore(persisted)
            elif hasattr(clock, "set"):
                clock.set(persisted)
            elif hasattr(clock, "set_now"):
                clock.set_now(persisted)
            elif hasattr(clock, "_now"):
                clock._now = persisted
        except Exception:  # noqa: BLE001
            return None
        self._persist_market_clock(persisted)
        return persisted

    @staticmethod
    def _merge_patterns(*groups: list[str]) -> list[str]:
        merged: list[str] = []
        for group in groups:
            for item in group or []:
                value = str(item)
                if value and value not in merged:
                    merged.append(value)
        return merged

    def _inherited_injection_patterns(
        self, conn, *, contact_id: str | None, thread_id: str | None, prospect_id: str | None
    ) -> list[str]:
        clauses: list[str] = []
        params: list[Any] = []
        if contact_id:
            clauses.append("contact_id=?")
            params.append(contact_id)
        if thread_id:
            clauses.append("thread_id=?")
            params.append(thread_id)
        if prospect_id:
            clauses.append("prospect_id=?")
            params.append(prospect_id)
        if not clauses:
            return []
        try:
            rows = conn.execute(
                "SELECT patterns FROM injection_flags WHERE " + " OR ".join(clauses),
                tuple(params),
            ).fetchall()
        except Exception:  # noqa: BLE001 - older databases lack the table
            return []
        merged: list[str] = []
        for row in rows:
            try:
                values = json.loads(row["patterns"] or "[]")
            except Exception:  # noqa: BLE001
                values = []
            if isinstance(values, list):
                merged = self._merge_patterns(merged, [str(value) for value in values])
        return merged

    def _remember_injection_flags(
        self,
        conn,
        *,
        contact_id: str | None,
        thread_id: str | None,
        prospect_id: str | None,
        patterns: list[str],
        now_iso: str,
    ) -> None:
        if not patterns:
            return
        if contact_id:
            scope_key = f"contact:{contact_id}"
        elif thread_id:
            scope_key = f"thread:{thread_id}"
        elif prospect_id:
            scope_key = f"prospect:{prospect_id}"
        else:
            return
        existing = conn.execute(
            "SELECT patterns FROM injection_flags WHERE scope_key=?", (scope_key,)
        ).fetchone()
        merged = list(patterns)
        if existing is not None:
            try:
                prior = json.loads(existing["patterns"] or "[]")
            except Exception:  # noqa: BLE001
                prior = []
            if isinstance(prior, list):
                merged = self._merge_patterns([str(v) for v in prior], merged)
        conn.execute(
            "INSERT OR REPLACE INTO injection_flags(scope_key, contact_id, thread_id, prospect_id, "
            "patterns, created_at) VALUES(?,?,?,?,?,?)",
            (
                scope_key,
                contact_id,
                thread_id,
                prospect_id,
                json.dumps(merged, sort_keys=True),
                now_iso,
            ),
        )

    def _work_injection_patterns(self, work_payload: dict[str, Any] | None) -> list[str]:
        if not isinstance(work_payload, dict):
            return []
        stored = work_payload.get("injection_patterns")
        if isinstance(stored, list) and stored:
            return [str(item) for item in stored if item]
        latest = work_payload.get("latest_event")
        text = latest.get("text") if isinstance(latest, dict) else None
        return detect_injection(str(text or ""))

    def _follow_up_receipt_times(
        self, conn, contact_id: str | None, now: datetime
    ) -> list[datetime]:
        """Receipt-backed follow-up times for one contact across opportunities."""
        if not contact_id:
            return []
        rows = conn.execute(
            "SELECT r.received_at FROM receipts r "
            "JOIN outbox_actions o ON o.action_id = r.action_id "
            "WHERE o.action_type='follow_up' AND COALESCE(o.contact_id, o.recipient)=? "
            "ORDER BY r.received_at, r.rowid",
            (contact_id,),
        ).fetchall()
        times: list[datetime] = []
        for row in rows:
            try:
                parsed = parse_iso(row["received_at"])
            except Exception:  # noqa: BLE001 - unreadable receipt time is not counted
                parsed = None
            if parsed is not None and parsed <= now:
                times.append(parsed)
        times.sort()
        return times

    def _follow_up_limits(self) -> dict[str, int]:
        """Owner rule R11 caps, tightened by runtime settings."""
        try:
            owner = self.registry.owner()
        except RegistryValidationError:
            owner = None
        return effective_follow_up_limits(
            owner,
            max_follow_ups=getattr(self.settings, "max_follow_ups", None),
            max_follow_ups_per_week=getattr(self.settings, "max_follow_ups_per_week", None),
        )

    def _follow_ups_in_window(
        self, conn, contact_id: str | None, now: datetime, *, limits: dict[str, int] | None = None
    ) -> int:
        limits = limits or self._follow_up_limits()
        cutoff = now - timedelta(days=int(limits["window_days"]))
        return sum(
            1 for sent_at in self._follow_up_receipt_times(conn, contact_id, now)
            if sent_at > cutoff
        )

    def _follow_up_window_opens_at(
        self,
        conn,
        contact_id: str | None,
        now: datetime,
        *,
        limits: dict[str, int] | None = None,
    ) -> datetime | None:
        """Earliest time the rolling weekly limit allows another follow-up."""
        limits = limits or self._follow_up_limits()
        limit = int(limits["max_follow_ups_per_week"])
        window_days = int(limits["window_days"])
        if limit <= 0 or window_days <= 0 or not contact_id:
            return None
        cutoff = now - timedelta(days=window_days)
        window = [
            sent_at
            for sent_at in self._follow_up_receipt_times(conn, contact_id, now)
            if sent_at > cutoff
        ]
        if len(window) < limit:
            return None
        return window[len(window) - limit] + timedelta(days=window_days)

    def _follow_up_span_opens_at(
        self,
        conn,
        contact_id: str | None,
        now: datetime,
        *,
        limits: dict[str, int] | None = None,
    ) -> datetime | None:
        """Earliest time the rolling span cap allows another follow-up."""
        limits = limits or self._follow_up_limits()
        limit = int(limits["max_follow_ups"])
        span_days = int(limits["span_days"])
        if limit <= 0 or span_days <= 0 or not contact_id:
            return None
        cutoff = now - timedelta(days=span_days)
        window = [
            sent_at
            for sent_at in self._follow_up_receipt_times(conn, contact_id, now)
            if sent_at > cutoff
        ]
        if len(window) < limit:
            return None
        return window[len(window) - limit] + timedelta(days=span_days)

    def _model_event_log(self) -> list[dict[str, Any]] | None:
        current = self.model
        for _ in range(4):
            if current is None:
                return None
            events = getattr(current, "events", None)
            if isinstance(events, list):
                return events
            current = getattr(current, "inner", None)
        return None

    def _model_event_count(self) -> int:
        events = self._model_event_log()
        if events is None:
            return 0
        try:
            return len(events)
        except Exception:
            return 0

    def _trace_model_events(
        self, run: dict[str, Any], work: dict[str, Any], agent_id: str, start: int
    ) -> None:
        events = self._model_event_log()
        if events is None:
            return
        try:
            snapshot = list(events[start:])
        except Exception:
            return
        work_id = work.get("work_item_id")
        run_id = run.get("run_id")
        for raw in snapshot:
            if not isinstance(raw, dict):
                continue
            if raw.get("work_item_id") not in (None, work_id):
                continue
            if raw.get("run_id") not in (None, run_id):
                continue
            data = dict(raw)
            data.setdefault("run_id", run_id)
            event_name = str(data.get("event") or "model_event")
            kind = TraceKind.MODEL_CALL if event_name in {"model_retry", "model_fallback"} else TraceKind.ERROR
            self._trace_now(
                kind,
                work_item_id=work_id,
                prospect_id=work.get("prospect_id"),
                agent_id=agent_id,
                model=data.get("answer_model") or data.get("to_model") or data.get("model"),
                data=data,
            )

    def _model_failure_details(self, exc: BaseException) -> dict[str, Any] | None:
        if isinstance(exc, ModelProviderError):
            error_class = getattr(exc, "error_class", None) or TRANSIENT
            status_code = getattr(exc, "status_code", None)
            retry_after = getattr(exc, "retry_after", None)
            label = getattr(exc, "error_label", None)
            if label:
                detail = str(label)
            elif status_code is not None:
                detail = f"http_{status_code}"
            else:
                detail = "provider_error"
            return {
                "error_class": error_class,
                "status_code": status_code,
                "retry_after": retry_after,
                "detail": detail,
            }
        if isinstance(exc, PromptBudgetExceeded):
            return {
                "error_class": PERMANENT,
                "status_code": None,
                "retry_after": None,
                "detail": "prompt_budget_exceeded",
            }
        return None

    def _settle_partial_usage(
        self,
        reservation_id: str,
        partial: list[dict[str, Any]],
        agent,
        fallback_note: str,
    ) -> bool:
        try:
            input_tokens = sum(int(row.get("input_tokens") or 0) for row in partial)
            output_tokens = sum(int(row.get("output_tokens") or 0) for row in partial)
            cost_usd = round(sum(float(row.get("cost_usd") or 0.0) for row in partial), 6)
            model = str(
                partial[-1].get("model")
                or agent.model.model
                or "scripted-operator-v1"
            )
            self.spend.settle(
                reservation_id,
                actual_usd=cost_usd,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model=model,
            )
            return True
        except Exception:
            self.spend.release(reservation_id, fallback_note)
            return False

    def _control(self, conn=None) -> dict[str, Any]:
        if conn is not None:
            row = conn.execute("SELECT * FROM control WHERE id=1").fetchone()
        else:
            row = self.db.fetch_one("SELECT * FROM control WHERE id=1")
        if row is None:
            return {"stopped": 0, "control_version": 0, "updated_at": self._now_iso(), "reason": None}
        return dict(row)

    def _ensure_control(self) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO control(id, stopped, control_version, updated_at, reason) VALUES(1, 0, 0, ?, NULL)",
                (self._now_iso(),),
            )

    def _seed_goal_from_registry(self) -> None:
        row = self.db.fetch_one("SELECT COUNT(*) AS c FROM goals")
        if row and int(row["c"]) > 0:
            return
        owner = self.registry.owner()
        now = self._now()
        with self._write_tx() as conn:
            for goal in owner.goals:
                conn.execute(
                    "INSERT INTO goals(goal_id, metric, target, window_start, window_end, counting_rule, created_at, active) "
                    "VALUES(?,?,?,?,?,?,?,1)",
                    (
                        goal.goal_id,
                        goal.metric,
                        goal.target,
                        iso(now),
                        iso(now + timedelta(days=goal.window_days)),
                        goal.count_rule if hasattr(goal, "count_rule") else goal.counting_rule,
                        iso(now),
                    ),
                )

    @staticmethod
    def _flow_id_for_event(event: InboundEvent) -> str:
        return hashlib.sha256(
            f"operator-flow:{event.source}:{event.external_event_id}".encode("utf-8")
        ).hexdigest()[:32]

    def _flow_trace_id_for_work(self, work_item_id: str | None, work_payload: dict[str, Any] | None = None) -> str:
        if not work_item_id:
            return hashlib.sha256(b"operator-flow:no-work").hexdigest()[:32]
        cached = self._flow_trace_cache.get(work_item_id)
        if cached:
            return cached
        if work_payload:
            flow = work_payload.get("flow_trace_id")
            if flow:
                self._flow_trace_cache[work_item_id] = str(flow)
                return str(flow)
        row = self.db.fetch_one("SELECT payload FROM work_items WHERE work_item_id=?", (work_item_id,))
        if row is not None:
            payload = self._safe_json(row["payload"])
            flow = payload.get("flow_trace_id")
            if flow:
                self._flow_trace_cache[work_item_id] = str(flow)
                return str(flow)
            event = payload.get("latest_event") or {}
            seed = event.get("event_id") or payload.get("source_event_id") or work_item_id
            flow = hashlib.sha256(f"operator-flow:{work_item_id}:{seed}".encode("utf-8")).hexdigest()[:32]
        else:
            flow = hashlib.sha256(f"operator-flow:{work_item_id}".encode("utf-8")).hexdigest()[:32]
        self._flow_trace_cache[work_item_id] = flow
        return flow

    def _resolve_flow_trace_id(self, conn, *, work_item_id: str | None = None, action_id: str | None = None) -> str | None:
        if action_id and not work_item_id:
            row = conn.execute("SELECT work_item_id FROM outbox_actions WHERE action_id=?", (action_id,)).fetchone()
            if row is not None:
                work_item_id = row["work_item_id"]
        if not work_item_id:
            return None
        cached = self._flow_trace_cache.get(work_item_id)
        if cached:
            return cached
        row = conn.execute("SELECT payload FROM work_items WHERE work_item_id=?", (work_item_id,)).fetchone()
        if row is None:
            return None
        payload = self._safe_json(row["payload"])
        flow = payload.get("flow_trace_id")
        if not flow:
            event = payload.get("latest_event") or {}
            seed = event.get("event_id") or payload.get("source_event_id") or work_item_id
            flow = hashlib.sha256(f"operator-flow:{work_item_id}:{seed}".encode("utf-8")).hexdigest()[:32]
        flow = str(flow)
        self._flow_trace_cache[work_item_id] = flow
        return flow

    def _trace(
        self,
        conn,
        kind: TraceKind | str,
        *,
        work_item_id: str | None = None,
        prospect_id: str | None = None,
        agent_id: str | None = None,
        action_id: str | None = None,
        model: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        data: dict[str, Any] | None = None,
        ts: str | None = None,
        flow_trace_id: str | None = None,
    ) -> str:
        trace_id = self._id("tr")
        kind_value = kind.value if isinstance(kind, TraceKind) else str(kind)
        trace_data = dict(data or {})
        resolved_flow = flow_trace_id
        if resolved_flow is None:
            try:
                resolved_flow = self._resolve_flow_trace_id(
                    conn, work_item_id=work_item_id, action_id=action_id
                )
            except Exception:
                resolved_flow = None
        if resolved_flow:
            trace_data.setdefault("flow_trace_id", resolved_flow)
            trace_data.setdefault("langfuse_trace_id", resolved_flow)
        conn.execute(
            "INSERT INTO traces(trace_id, seq, ts, kind, work_item_id, prospect_id, agent_id, action_id, model, "
            "input_tokens, output_tokens, cost_usd, data) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                trace_id,
                None,
                ts or self._now_iso(),
                kind_value,
                work_item_id,
                prospect_id,
                agent_id,
                action_id,
                model,
                input_tokens,
                output_tokens,
                cost_usd,
                json.dumps(trace_data, sort_keys=True, default=str),
            ),
        )
        return trace_id

    def _trace_now(self, kind: TraceKind | str, **kwargs: Any) -> str:
        with self._write_tx() as conn:
            return self._trace(conn, kind, **kwargs)

    def _action_row(self, conn, action_id: str):
        return conn.execute("SELECT * FROM outbox_actions WHERE action_id=?", (action_id,)).fetchone()

    def _contact(self, conn, contact_id: str | None):
        if not contact_id:
            return None
        return conn.execute("SELECT * FROM contacts WHERE contact_id=?", (contact_id,)).fetchone()

    def _prospect_row(self, conn, prospect_id: str | None):
        if not prospect_id:
            return None
        return conn.execute("SELECT * FROM prospects WHERE prospect_id=?", (prospect_id,)).fetchone()

    def _opportunity_row(self, conn, prospect_id: str | None, opportunity_id: str | None = None):
        if opportunity_id:
            return conn.execute("SELECT * FROM opportunities WHERE opportunity_id=?", (opportunity_id,)).fetchone()
        if not prospect_id:
            return None
        return conn.execute(
            "SELECT * FROM opportunities WHERE prospect_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (prospect_id,),
        ).fetchone()

    def _is_suppressed(self, conn, contact_id: str | None) -> bool:
        if not contact_id:
            return False
        row = conn.execute(
            "SELECT 1 FROM contact_suppressions WHERE contact_id=? AND active=1 LIMIT 1", (contact_id,)
        ).fetchone()
        if row:
            return True
        contact = conn.execute("SELECT consent FROM contacts WHERE contact_id=?", (contact_id,)).fetchone()
        return bool(contact and contact["consent"] in {"opted_out", "forgotten"})

    def _on_hold(self, conn, contact_id: str | None) -> bool:
        if not contact_id:
            return False
        row = conn.execute(
            "SELECT 1 FROM contact_holds WHERE contact_id=? AND status='active' LIMIT 1", (contact_id,)
        ).fetchone()
        return bool(row)

    def _enqueue_work(
        self,
        conn,
        *,
        purpose: str,
        cause_key: str,
        prospect_id: str | None = None,
        opportunity_id: str | None = None,
        inbound_event_id: str | None = None,
        payload: dict[str, Any] | None = None,
        created_at: str | None = None,
        work_item_id: str | None = None,
    ) -> tuple[str, bool]:
        existing = conn.execute("SELECT work_item_id FROM work_items WHERE cause_key=?", (cause_key,)).fetchone()
        if existing:
            return existing["work_item_id"], False
        work_item_id = work_item_id or self._id("work")
        now_iso = created_at or self._now_iso()
        conn.execute(
            "INSERT INTO work_items(work_item_id, prospect_id, opportunity_id, inbound_event_id, cause_key, purpose, "
            "status, payload, created_at, updated_at, retry_count) VALUES(?,?,?,?,?,?,?,?,?,?,0)",
            (
                work_item_id,
                prospect_id,
                opportunity_id,
                inbound_event_id,
                cause_key,
                purpose,
                WorkStatus.QUEUED.value,
                json.dumps(payload or {}, sort_keys=True),
                now_iso,
                now_iso,
            ),
        )
        return work_item_id, True

    def _update_opportunity(self, conn, opp_id: str | None, *, fields: dict[str, Any] | None = None, **columns: Any) -> None:
        if not opp_id:
            return
        row = conn.execute("SELECT * FROM opportunities WHERE opportunity_id=?", (opp_id,)).fetchone()
        if row is None:
            return
        merged_fields = json.loads(row["fields"] or "{}")
        if fields:
            merged_fields.update(fields)
        sets = ["fields=?", "updated_at=?"]
        params: list[Any] = [json.dumps(merged_fields, sort_keys=True), self._now_iso()]
        for key, value in columns.items():
            sets.append(f"{key}=?")
            params.append(value)
        params.append(opp_id)
        conn.execute(f"UPDATE opportunities SET {', '.join(sets)} WHERE opportunity_id=?", params)

    def run_until_idle(self, *, max_steps: int = 300, dispatch: bool = True) -> dict[str, Any]:
        processed = 0
        dispatched = 0
        statuses: list[str] = []
        consecutive_model_failures = 0
        for _ in range(max_steps):
            progressed = False
            if dispatch:
                d = self.dispatch_tick()
                dispatched += int(d.get("dispatched", 0))
                if int(d.get("dispatched", 0)) or int(d.get("reconciled", 0)):
                    progressed = True
            result = self.process_next()
            if result is None:
                if progressed:
                    continue
                break
            status = result.get("status")
            statuses.append(status)
            if status in {"stopped", "skipped_active_lease"}:
                break
            model_failure = bool(result.get("model_failure"))
            if status == "deferred":
                if not model_failure:
                    break
                consecutive_model_failures += 1
                if result.get("error_class") == PROVIDER_BLOCKED:
                    break
                if consecutive_model_failures >= 3:
                    break
                continue
            if status == "dead_lettered" and model_failure:
                consecutive_model_failures += 1
                if consecutive_model_failures >= 3:
                    break
                continue
            if status in {"quarantined"}:
                progressed = True
                continue
            if status == "error":
                break
            processed += 1
            consecutive_model_failures = 0
            progressed = True
            if not dispatch:
                continue
        if dispatch:
            # final dispatch pass after processing
            d = self.dispatch_tick()
            dispatched += int(d.get("dispatched", 0))
        return {"processed": processed, "dispatched": dispatched, "statuses": statuses}
