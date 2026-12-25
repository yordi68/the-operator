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

EXPLICIT_OPTOUT_RE = re.compile(
    r"(?:"
    r"\bstop\s+(?:contacting|emailing|e-mailing|messaging|texting|calling|writing\s+to|"
    r"sending|reaching\s+out(?:\s+to)?)\b"
    r"|\bstop\s+(?:all\s+)?(?:e-?mails?|messages?|texts?|calls?|contact|outreach|writing|these|those)\b"
    r"|\b(?:do\s+not|don't|dont|never)\s+(?:e-?mail|message|text|call|contact|write\s+to)\b"
    r"|\b(?:do\s+not|don't|dont|never)\s+send\s+(?:me\s+)?(?:any\s+)?(?:more\s+)?(?:e-?mails?|messages?)\b"
    r"|\bno\s+more\s+(?:e-?mails?|messages?|texts?|calls?|contact|outreach)\b"
    r"|\b(?:unsubscribe|opt\s+me\s+out|opt\s+out|leave\s+(?:me|us)\s+alone|remove\s+(?:me|us)|"
    r"take\s+(?:me|us)\s+off)\b"
    r"|\b(?:rather|prefer(?:\s+it)?(?:\s+if)?)\s+(?:that\s+)?you\s+(?:didn't|don't|did\s+not|do\s+not|not)\s+"
    r"(?:e-?mail|message|text|call|contact|write\s+to)\b"
    r"|(?:^|[.!?\n])\s*(?:ok(?:ay)?[,\s]+)?(?:please\s+|just\s+)?stop\s*[.!?]*\s*$"
    r")",
    re.I,
)

# Opt-out-adjacent wording that is not clear enough to suppress; hold and ask the owner.
AMBIGUOUS_OPTOUT_RE = re.compile(
    r"(?:"
    r"\b(?:stop|quit|cease)\s+(?:it|that|this)\b"
    r"|\b(?:stop|quit|cease)\s+(?:asking|following\s+up|chasing|nagging)\b"
    r"|\b(?:maybe|might|perhaps|possibly|not\s+sure|thinking\s+about|considering|wondering)\b"
    r"[^.!?\n]*\b(?:stop|unsubscribe|opt\s+out|e-?mails?|messages?|contact)\b"
    r"|\b(?:fewer|less|reduce|slow\s+down|pause|hold\s+off|take\s+a\s+break\s+from)\b"
    r"[^.!?\n]*\b(?:e-?mails?|messages?|contact|outreach)\b"
    r"|\b(?:e-?mails?|messages?|contact|outreach)\b[^.!?\n]*\b(?:too\s+many|too\s+frequent|overwhelming)\b"
    r"|\b(?:stop|unsubscribe|opt\s+out)\s*\?\s*$"
    r")",
    re.I,
)


def _is_explicit_opt_out(text: str | None) -> bool:
    value = (text or "").replace("\u2019", "'")
    return bool(EXPLICIT_OPTOUT_RE.search(value))


def _is_ambiguous_opt_out(text: str | None) -> bool:
    value = (text or "").replace("\u2019", "'")
    if _is_explicit_opt_out(value):
        return False
    return bool(AMBIGUOUS_OPTOUT_RE.search(value))

# Proposal authority comes from each agent registry entry (`proposal_kinds`
# and `task_kinds`). Entries that omit proposal_kinds still get kinds inferred
# from their declared proposal tools; no built-in role list lives in code.
TOOL_KIND_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("research_finding", "finding"), "research_finding"),
    (("stakeholder", "owner_question"), "owner_discovery_question"),
    (("pilot_order", "order"), "pilot_order"),
    (("status_update", "status"), "status_update"),
    (("pilot_terms", "terms"), "pilot_terms"),
    (("booking", "book_call"), "booking"),
    (("quote",), "quote"),
    (("message",), "message"),
    (("handoff",), "handoff"),
    (("report",), "owner_report"),
)
PROPOSAL_KINDS_WITH_CONTACT = {
    "message", "quote", "booking", "status_update", "pilot_order",
}
# Model-failure retry ladder (real wall time): 1, 5, 15, then 60 minutes.
MODEL_RETRY_DELAY_SECONDS = (60, 300, 900, 3600)
MODEL_PROVIDER_BLOCKED_RETRY_SECONDS = 900
# A reply rejected by the checks is retried at most this many times before
# the owner receives a notice.
REJECTED_REPLY_MAX_RETRIES = 2
REJECTED_REPLY_TERMINAL_REASONS = {
    "duplicate_active_operation",
    "contact_opted_out",
    "contact_on_hold",
    "unverified_origin",
    "provenance_mismatch",
    "stale_lease",
    "control_version_changed",
}


class WorkItemInvalid(ValueError):
    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class WorkDeferred(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FencedRun(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CommandRejected(ValueError):
    """An owner command was authenticated but rejected by state/binding checks."""


class OperatorService(DispatchMixin, HeartbeatMixin):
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

    # ------------------------------------------------------------------ durable schema extensions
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

    # ------------------------------------------------------------------ deferred telemetry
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

    # ------------------------------------------------------------------ ids/time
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

    # ------------------------------------------------------------------ market clock persistence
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

    # ------------------------------------------------------------------ injection / follow-up limits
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

    # ------------------------------------------------------------------ session brief
    def apply_session_brief(
        self,
        run_id: str,
        brief: Any,
        goal: Any = None,
        products: Any = None,
        owner_brief_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and load the owner's session brief into the registries.

        The Sim Hours brief format is not confirmed, so structured values are
        mapped onto the registry schemas and validated there.  Anything that
        cannot be validated is returned in ``issues``, traced and sent to the
        owner through the owner notice queue; it is never applied partially or
        silently.  Existing owner rules are never removed and spend limits are
        never raised by brief input.
        """
        run_id = str(run_id or "").strip()
        if not run_id:
            return {"run_id": run_id, "issues": [{"field": "run_id", "reason": "missing"}]}
        existing_state = self.db.fetch_one(
            "SELECT result FROM session_brief_applications WHERE run_id=?", (run_id,)
        )
        if existing_state is not None:
            return self._safe_json(existing_state["result"])

        now = self._now()
        now_iso = iso(now)
        issues: list[dict[str, Any]] = []

        def issue(field: str, reason: str, **extra: Any) -> None:
            entry: dict[str, Any] = {"field": field, "reason": reason}
            entry.update(extra)
            issues.append(entry)

        brief_json: Any = None
        if isinstance(brief, str):
            stripped = brief.strip()
            if stripped[:1] in {"{", "["}:
                try:
                    brief_json = json.loads(stripped)
                except Exception as exc:  # noqa: BLE001
                    issue("brief", "json_unparseable", error_type=type(exc).__name__)
            elif stripped:
                # Prose is kept with the session but nothing in it is applied.
                issue("brief", "prose_not_loaded_review_prices_rules_and_goal")
        elif isinstance(brief, (dict, list)):
            brief_json = brief
        products_value = products
        if isinstance(products_value, str):
            stripped_products = products_value.strip()
            if stripped_products:
                try:
                    products_value = json.loads(stripped_products)
                except Exception as exc:  # noqa: BLE001
                    issue("products", "json_unparseable", error_type=type(exc).__name__)
                    products_value = None
            else:
                products_value = None

        owner = self.registry.owner()
        owner_data = owner.model_dump(mode="json")
        owner_changed = False

        # ---------- products
        product_aliases = {
            "product_id": "product_id", "productId": "product_id", "id": "product_id",
            "version": "version", "status": "status",
            "owner_id": "owner_id", "ownerId": "owner_id",
            "name": "name", "title": "name", "display_name": "name",
            "delivers": "delivers", "description": "delivers", "offer": "delivers",
            "for_whom": "for_whom", "forWhom": "for_whom",
            "fit_signals": "fit_signals", "fitSignals": "fit_signals",
            "non_fit_signals": "non_fit_signals", "nonFitSignals": "non_fit_signals",
            "pricing": "pricing",
            "price_credits": "price_credits", "price": "price_credits",
            "list_price_credits": "price_credits", "new_price_credits": "price_credits",
            "price_revision_id": "price_revision_id",
            "priceRevisionId": "price_revision_id", "price_revision": "price_revision_id",
            "currency": "currency",
            "discount_policy": "discount_policy", "discountPolicy": "discount_policy",
            "effective_at": "effective_at", "effectiveAt": "effective_at",
            "pilot_terms": "pilot_terms", "pilotTerms": "pilot_terms",
            "claims": "claims", "limits": "limits",
            "delivery_channel": "delivery_channel", "deliveryChannel": "delivery_channel",
            "capacity": "capacity", "objections": "objections", "lineage": "lineage",
        }
        pricing_aliases = {
            "list_price_credits": "list_price_credits", "price_credits": "list_price_credits",
            "price": "list_price_credits", "new_price_credits": "list_price_credits",
            "price_revision_id": "price_revision_id", "priceRevisionId": "price_revision_id",
            "price_revision": "price_revision_id", "revision": "price_revision_id",
            "currency": "currency",
            "discount_policy": "discount_policy", "discountPolicy": "discount_policy",
            "effective_at": "effective_at", "effectiveAt": "effective_at",
        }

        def _extract_products(value: Any, field: str) -> list[tuple[Any, dict[str, Any]]]:
            found: list[tuple[Any, dict[str, Any]]] = []
            if value is None:
                return found
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if isinstance(item, dict):
                        wrapper_keys = [k for k in ("products", "items", "entries", "offers") if k in item]
                        if len(item) == 1 and wrapper_keys and isinstance(item[wrapper_keys[0]], (list, dict)):
                            found.extend(_extract_products(item[wrapper_keys[0]], field))
                        else:
                            found.append((index, item))
                    else:
                        issue(field, "product_entry_not_object", index=index)
                return found
            if isinstance(value, dict):
                for key in ("products", "items", "entries", "offers"):
                    if key in value and isinstance(value[key], (list, dict)):
                        return _extract_products(value[key], field)
                if any(
                    key in value
                    for key in ("product_id", "productId", "id", "pricing", "price", "price_credits", "list_price_credits")
                ):
                    return [(None, value)]
                if any(
                    key in value
                    for key in (
                        "rules", "owner_rules", "ownerRules", "prices", "product_prices",
                        "price_changes", "goal", "goals", "spend_limits", "spendLimits",
                        "owner", "discount_policy", "discountPolicy",
                    )
                ):
                    return found
                for key, item in value.items():
                    if isinstance(item, dict):
                        entry = dict(item)
                        entry.setdefault("product_id", key)
                        found.append((str(key), entry))
                    elif field == "products":
                        issue(field, "product_entry_not_object", product_id=str(key))
                return found
            if field == "products":
                issue(field, "invalid_shape", value_type=type(value).__name__)
            return found

        product_layers: list[tuple[str, Any]] = []
        if brief_json is not None:
            product_layers.append(("brief", brief_json))
        if products_value is not None:
            product_layers.append(("products", products_value))
        for source_field, source_value in (("brief", brief_json), ("products", products_value)):
            if not isinstance(source_value, dict):
                continue
            for price_key in ("prices", "product_prices", "price_changes"):
                if price_key not in source_value or source_value.get(price_key) is None:
                    continue
                raw_prices = source_value[price_key]
                price_entries: list[dict[str, Any]] = []
                if isinstance(raw_prices, dict):
                    for pid, pval in raw_prices.items():
                        if isinstance(pval, dict):
                            entry = dict(pval)
                            entry.setdefault("product_id", pid)
                            price_entries.append(entry)
                        elif isinstance(pval, (int, float, str)) and not isinstance(pval, bool):
                            price_entries.append({"product_id": pid, "price_credits": pval})
                        else:
                            issue(source_field, "invalid_price_entry", product_id=str(pid))
                elif isinstance(raw_prices, list):
                    for price_index, pval in enumerate(raw_prices):
                        if isinstance(pval, dict):
                            price_entries.append(pval)
                        else:
                            issue(source_field, "invalid_price_entry", index=price_index)
                else:
                    issue(source_field, "invalid_prices", value_type=type(raw_prices).__name__)
                if price_entries:
                    product_layers.append((f"{source_field}:{price_key}", {"products": price_entries}))

        existing_products: dict[str, Any] = {}
        for record in self.registry.list_records("product"):
            try:
                existing_products[record.entry_id] = validate_entry("product", record.data)
            except Exception:  # noqa: BLE001
                continue

        pending_products: dict[str, dict[str, Any]] = {}
        product_actions: dict[str, str] = {}
        for layer_field, layer_value in product_layers:
            for index, raw in _extract_products(layer_value, layer_field):
                normalized: dict[str, Any] = {}
                unknown_keys: list[str] = []
                for raw_key, raw_value in raw.items():
                    mapped = product_aliases.get(str(raw_key))
                    if mapped is None:
                        unknown_keys.append(str(raw_key))
                        continue
                    if mapped in normalized and normalized[mapped] != raw_value:
                        unknown_keys.append(f"conflicting:{raw_key}")
                        continue
                    normalized[mapped] = raw_value
                product_id_raw = normalized.get("product_id")
                product_id = str(product_id_raw).strip() if product_id_raw is not None else ""
                if unknown_keys:
                    issue(layer_field, "unknown_product_fields", product_id=product_id or None,
                          index=index, fields=sorted(unknown_keys)[:10])
                    continue
                if not product_id:
                    issue(layer_field, "product_id_missing", index=index)
                    continue
                pricing_input: dict[str, Any] = {}
                pricing_raw = normalized.get("pricing")
                if pricing_raw is not None:
                    if not isinstance(pricing_raw, dict):
                        issue(layer_field, "invalid_pricing", product_id=product_id, index=index)
                        continue
                    bad_pricing = []
                    for pk, pv in pricing_raw.items():
                        mapped_pk = pricing_aliases.get(str(pk))
                        if mapped_pk is None:
                            bad_pricing.append(str(pk))
                        else:
                            pricing_input[mapped_pk] = pv
                    if bad_pricing:
                        issue(layer_field, "unknown_pricing_fields", product_id=product_id,
                              index=index, fields=sorted(bad_pricing)[:10])
                        continue
                for pk in ("price_credits", "price_revision_id", "currency", "discount_policy", "effective_at"):
                    if pk in normalized:
                        target_key = "list_price_credits" if pk == "price_credits" else pk
                        pricing_input[target_key] = normalized[pk]

                current = pending_products.get(product_id) or existing_products.get(product_id)
                is_new = current is None
                if is_new and (":prices" in layer_field or ":price_changes" in layer_field or ":product_prices" in layer_field):
                    issue(layer_field, "unknown_product_for_price", product_id=product_id, index=index)
                    continue
                if is_new:
                    data: dict[str, Any] = {
                        "product_id": product_id,
                        "version": str(normalized.get("version") or "1.0.0"),
                        "status": str(normalized.get("status") or "active"),
                        "owner_id": str(normalized.get("owner_id") or owner.owner_id),
                        "name": str(normalized.get("name") or product_id),
                        "delivers": str(normalized.get("delivers") or ""),
                        "for_whom": str(normalized.get("for_whom") or ""),
                        "fit_signals": list(normalized.get("fit_signals") or []),
                        "non_fit_signals": list(normalized.get("non_fit_signals") or []),
                        "pricing": {
                            "price_revision_id": "V1",
                            "list_price_credits": None,
                            "currency": "simulated_credits",
                            "discount_policy": "list price only; no discounts",
                            "effective_at": None,
                        },
                        "pilot_terms": dict(normalized.get("pilot_terms") or {}),
                        "claims": list(normalized.get("claims") or []),
                        "limits": list(normalized.get("limits") or []),
                        "delivery_channel": dict(
                            normalized.get("delivery_channel") or {"adapter": "simhours_market_v1", "config": {}}
                        ),
                        "capacity": dict(normalized.get("capacity") or {}),
                        "objections": list(normalized.get("objections") or []),
                        "lineage": str(
                            normalized.get("lineage")
                            or f"Registered from the Sim Hours session brief for run {run_id}"
                        ),
                    }
                    previous_data = None
                    previous_version = None
                    if "pricing" in normalized:
                        pass
                else:
                    data = current.model_dump(mode="json") if hasattr(current, "model_dump") else dict(current)
                    previous_data = json.loads(json.dumps(data, sort_keys=True, default=str))
                    previous_version = str(data.get("version") or "1.0.0")
                for key in (
                    "name", "delivers", "for_whom", "fit_signals", "non_fit_signals",
                    "pilot_terms", "claims", "limits", "delivery_channel", "capacity",
                    "objections", "lineage", "status", "owner_id",
                ):
                    if key in normalized:
                        data[key] = normalized[key]
                if is_new:
                    if "version" in normalized:
                        data["version"] = normalized["version"]
                elif "version" in normalized and normalized["version"] != data.get("version"):
                    data["version"] = normalized["version"]
                pricing_updated = bool(pricing_input)
                if pricing_input:
                    pricing = data.setdefault("pricing", {})
                    if "list_price_credits" in pricing_input:
                        raw_price = pricing_input["list_price_credits"]
                        if isinstance(raw_price, bool):
                            issue(layer_field, "invalid_price", product_id=product_id, index=index)
                            continue
                        try:
                            price_int = int(raw_price)
                        except (TypeError, ValueError):
                            issue(layer_field, "invalid_price", product_id=product_id, index=index)
                            continue
                        if price_int <= 0 or price_int != raw_price:
                            issue(layer_field, "invalid_price", product_id=product_id, index=index)
                            continue
                        if pricing.get("list_price_credits") != price_int:
                            pricing["list_price_credits"] = price_int
                            if is_new:
                                pricing.setdefault("price_revision_id", "V1")
                            elif "price_revision_id" not in pricing_input:
                                rev_match = re.match(r"^V(\d+)$", str(pricing.get("price_revision_id") or "V1"))
                                pricing["price_revision_id"] = f"V{(int(rev_match.group(1)) + 1) if rev_match else 2}"
                            if "effective_at" not in pricing_input:
                                pricing["effective_at"] = now_iso
                        pricing_updated = True
                    for pk in ("price_revision_id", "currency", "discount_policy", "effective_at"):
                        if pk in pricing_input:
                            pricing[pk] = pricing_input[pk]
                if is_new and data.get("pricing", {}).get("list_price_credits") is None:
                    issue(layer_field, "product_price_missing", product_id=product_id, index=index)
                    continue
                if (
                    not is_new
                    and previous_data is not None
                    and json.loads(json.dumps(data, sort_keys=True, default=str)) == previous_data
                ):
                    continue
                if not is_new:
                    if "version" not in normalized:
                        data["version"] = next_version(previous_version or "1.0.0", "minor")
                    if "lineage" not in normalized and pricing_updated:
                        old_price = (previous_data or {}).get("pricing", {}).get("list_price_credits")
                        new_price = data.get("pricing", {}).get("list_price_credits")
                        suffix = f" | brief update {now_iso}: price {old_price} -> {new_price}"
                        data["lineage"] = str(data.get("lineage") or "") + suffix
                try:
                    validated = validate_entry("product", data)
                    data = validated.model_dump(mode="json")
                except Exception as exc:  # noqa: BLE001
                    issue(layer_field, "product_validation_failed", product_id=product_id,
                          index=index, error=str(exc)[:240])
                    continue
                pending_products[product_id] = validated
                product_actions[product_id] = "created" if is_new else "updated"

        # ---------- owner rules, limits, discount policy and goals
        owner_sources: list[dict[str, Any]] = []
        for candidate in (brief_json, products_value):
            if isinstance(candidate, dict):
                if id(candidate) not in {id(src) for src in owner_sources}:
                    owner_sources.append(candidate)
                nested_owner = candidate.get("owner")
                if isinstance(nested_owner, dict) and id(nested_owner) not in {id(src) for src in owner_sources}:
                    owner_sources.append(nested_owner)

        rule_aliases = {
            "rule_id": "rule_id", "ruleId": "rule_id", "id": "rule_id",
            "text": "text", "rule": "text", "rule_text": "text",
            "description": "text", "value": "text",
            "scope": "scope", "owner_id": "owner_id", "ownerId": "owner_id",
            "source": "source", "created_at": "created_at", "createdAt": "created_at",
        }
        rule_inputs: list[Any] = []
        for src in owner_sources:
            for key in ("rules", "owner_rules", "ownerRules"):
                if key not in src or src.get(key) is None:
                    continue
                value = src.get(key)
                if isinstance(value, list):
                    rule_inputs.extend(value)
                elif isinstance(value, dict):
                    for rule_key, rule_value in value.items():
                        if isinstance(rule_value, dict):
                            entry = dict(rule_value)
                            entry.setdefault("rule_id", rule_key)
                            rule_inputs.append(entry)
                        else:
                            rule_inputs.append({"rule_id": rule_key, "text": str(rule_value)})
                else:
                    issue("rules", "invalid_rule_list", value_type=type(value).__name__)

        rules_by_id: dict[str, dict[str, Any]] = {
            str(rule.get("rule_id")): dict(rule) for rule in owner_data.get("rules") or []
        }
        rules_applied: list[str] = []
        for rule_index, raw_rule in enumerate(rule_inputs):
            if isinstance(raw_rule, str):
                if not raw_rule.strip():
                    issue("rules", "empty_rule", index=rule_index)
                    continue
                candidate = {
                    "rule_id": f"brief-rule-{rule_index + 1:02d}",
                    "text": raw_rule.strip(),
                    "scope": "business",
                }
            elif isinstance(raw_rule, dict):
                candidate = {"scope": "business", "owner_id": owner.owner_id}
                bad_rule_keys: list[str] = []
                for rk, rv in raw_rule.items():
                    mapped = rule_aliases.get(str(rk))
                    if mapped is None:
                        bad_rule_keys.append(str(rk))
                        continue
                    candidate[mapped] = rv
                if bad_rule_keys:
                    issue("rules", "unknown_rule_fields", index=rule_index,
                          fields=sorted(bad_rule_keys)[:10])
                    continue
                if not candidate.get("rule_id"):
                    candidate["rule_id"] = f"brief-rule-{rule_index + 1:02d}"
                candidate["rule_id"] = str(candidate["rule_id"])
                candidate.setdefault("owner_id", owner.owner_id)
            else:
                issue("rules", "rule_not_object", index=rule_index)
                continue
            try:
                validated_rule = OwnerRule.model_validate(candidate).model_dump(mode="json")
            except Exception as exc:  # noqa: BLE001
                issue("rules", "invalid_rule", index=rule_index, error=str(exc)[:240])
                continue
            previous_rule = rules_by_id.get(validated_rule["rule_id"])
            if (
                previous_rule
                and previous_rule.get("text") == validated_rule.get("text")
                and previous_rule.get("scope", "business") == validated_rule.get("scope", "business")
            ):
                continue
            rules_by_id[validated_rule["rule_id"]] = validated_rule
            rules_applied.append(validated_rule["rule_id"])
            owner_changed = True
        owner_data["rules"] = list(rules_by_id.values())

        limit_aliases = {
            "total_usd": "total_usd", "totalUsd": "total_usd", "total": "total_usd",
            "daily_usd": "daily_usd", "dailyUsd": "daily_usd", "daily": "daily_usd",
            "per_agent_daily_usd": "per_agent_daily_usd",
            "perAgentDailyUsd": "per_agent_daily_usd",
            "per_agent_daily": "per_agent_daily_usd",
        }
        for src in owner_sources:
            for key in ("spend_limits", "spendLimits"):
                if key not in src or src.get(key) is None:
                    continue
                raw_limits = src.get(key)
                if not isinstance(raw_limits, dict):
                    issue("limits", "invalid_spend_limits", value_type=type(raw_limits).__name__)
                    continue
                normalized_limits: dict[str, Any] = {}
                bad_limit_keys = []
                for lk, lv in raw_limits.items():
                    mapped = limit_aliases.get(str(lk))
                    if mapped is None:
                        bad_limit_keys.append(str(lk))
                    else:
                        normalized_limits[mapped] = lv
                if bad_limit_keys:
                    issue("limits", "unknown_limit_fields", fields=sorted(bad_limit_keys)[:10])
                    continue
                try:
                    validated_limits = SpendLimits.model_validate(normalized_limits)
                except Exception as exc:  # noqa: BLE001
                    issue("limits", "invalid_spend_limits", error=str(exc)[:240])
                    continue
                current_limits = SpendLimits.model_validate(owner_data.get("spend_limits") or owner.spend_limits.model_dump())
                new_limits = validated_limits.model_dump()
                current_map = current_limits.model_dump()
                if any(
                    float(new_limits[k]) > float(current_map[k]) + 1e-9
                    for k in ("total_usd", "daily_usd", "per_agent_daily_usd")
                ):
                    issue(
                        "limits",
                        "spend_limit_increase_not_allowed",
                        requested=new_limits,
                        current=current_map,
                    )
                    continue
                if new_limits != current_map:
                    owner_data["spend_limits"] = new_limits
                    owner_changed = True
        for src in owner_sources:
            for key in ("discount_policy", "discountPolicy"):
                if key not in src or src.get(key) is None:
                    continue
                value = src.get(key)
                if not isinstance(value, str) or not value.strip():
                    issue("discount_policy", "invalid_discount_policy")
                    continue
                if value.strip() != owner_data.get("discount_policy"):
                    owner_data["discount_policy"] = value.strip()
                    owner_changed = True

        goal_inputs: list[Any] = []
        if goal is not None:
            goal_inputs.append(goal)
        for src in owner_sources:
            for key in ("goal", "goals"):
                if key not in src or src.get(key) is None:
                    continue
                value = src.get(key)
                if isinstance(value, list):
                    goal_inputs.extend(value)
                else:
                    goal_inputs.append(value)
        goal_alias = {
            "goal_id": "goal_id", "goalId": "goal_id",
            "metric": "metric", "measure": "metric",
            "target": "target", "goal_target": "target", "goalTarget": "target",
            "window_days": "window_days", "windowDays": "window_days", "window": "window_days",
            "counting_rule": "counting_rule", "countingRule": "counting_rule",
            "text": "text",
        }
        active_goal_row = self.db.fetch_one(
            "SELECT * FROM goals WHERE active=1 ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
        fallback_target: float | None = None
        if active_goal_row is not None:
            try:
                fallback_target = float(active_goal_row["target"])
            except Exception:  # noqa: BLE001
                fallback_target = None
        if fallback_target is None and owner.goals:
            fallback_target = float(owner.goals[0].target)

        validated_goals: list[OwnerGoal] = []
        goal_applied: dict[str, Any] | None = None
        seen_goal_signatures: set[str] = set()
        for goal_index, raw_goal in enumerate(goal_inputs):
            if not isinstance(raw_goal, dict):
                issue("goal", "invalid_goal", index=goal_index, value_type=type(raw_goal).__name__)
                continue
            normalized_goal: dict[str, Any] = {}
            for gk, gv in raw_goal.items():
                mapped = goal_alias.get(str(gk))
                if mapped is not None:
                    normalized_goal[mapped] = gv
            metric = normalized_goal.get("metric")
            text = normalized_goal.get("text")
            if metric is None or not str(metric).strip():
                issue("goal", "goal_measure_missing", index=goal_index)
                continue
            metric = str(metric).strip()
            target_raw = normalized_goal.get("target")
            target_source = "brief"
            if target_raw is None:
                target = fallback_target
                target_source = "existing_owner_goal"
            else:
                if isinstance(target_raw, bool):
                    issue("goal", "invalid_goal_target", index=goal_index)
                    continue
                try:
                    target = float(target_raw)
                except (TypeError, ValueError):
                    issue("goal", "invalid_goal_target", index=goal_index)
                    continue
            if target is None or target <= 0:
                issue("goal", "invalid_goal_target", index=goal_index)
                continue
            window_raw = normalized_goal.get("window_days", 28)
            if isinstance(window_raw, bool):
                issue("goal", "invalid_goal_window", index=goal_index)
                continue
            try:
                window_days = int(window_raw)
            except (TypeError, ValueError):
                issue("goal", "invalid_goal_window", index=goal_index)
                continue
            if window_days <= 0:
                issue("goal", "invalid_goal_window", index=goal_index)
                continue
            counting_rule = str(
                normalized_goal.get("counting_rule")
                or text
                or f"{metric} measured as stated in the owner brief"
            )
            goal_id = str(normalized_goal.get("goal_id") or f"simhours-{run_id}")
            candidate_goal = {
                "goal_id": goal_id,
                "metric": metric,
                "target": target,
                "window_days": window_days,
                "counting_rule": counting_rule,
            }
            signature = json.dumps(
                [metric, target, window_days, counting_rule, goal_id], sort_keys=True, default=str
            )
            if signature in seen_goal_signatures:
                continue
            seen_goal_signatures.add(signature)
            try:
                validated_goal = OwnerGoal.model_validate(candidate_goal)
            except Exception as exc:  # noqa: BLE001
                issue("goal", "invalid_goal", index=goal_index, error=str(exc)[:240])
                continue
            validated_goals.append(validated_goal)
            goal_rows = list(owner_data.get("goals") or [])
            replaced = False
            for idx, existing_goal in enumerate(goal_rows):
                if existing_goal.get("goal_id") == validated_goal.goal_id:
                    goal_rows[idx] = validated_goal.model_dump(mode="json")
                    replaced = True
                    break
            if not replaced:
                goal_rows.append(validated_goal.model_dump(mode="json"))
            owner_data["goals"] = goal_rows
            owner_changed = True
            goal_applied = {
                **validated_goal.model_dump(mode="json"),
                "target_source": target_source,
            }

        owner_version_after = owner.version
        owner_validated = None
        if owner_changed:
            owner_data["version"] = next_version(owner.version, "minor")
            try:
                owner_validated = validate_entry("owner", owner_data)
            except Exception as exc:  # noqa: BLE001
                issue("owner", "owner_validation_failed", error=str(exc)[:240])
                owner_validated = None
                owner_changed = False
            else:
                owner_version_after = owner_validated.version

        result: dict[str, Any] = {
            "run_id": run_id,
            "owner_brief_id": owner_brief_id,
            "products_applied": [
                {"product_id": pid, "version": validated.version, "action": product_actions.get(pid, "updated")}
                for pid, validated in pending_products.items()
            ],
            "owner_version": owner_version_after,
            "rules_applied": rules_applied,
            "goal_applied": goal_applied,
            "issues": issues,
        }
        try:
            with self._write_tx() as conn:
                for product_id, validated_product in pending_products.items():
                    self.registry.insert_entry(
                        "product",
                        validated_product.model_dump(mode="json"),
                        status="active",
                        effective_at=now,
                        created_at=now,
                        change_reason="simhours_session_brief",
                        supersede=True,
                        conn=conn,
                    )
                if owner_changed and owner_validated is not None:
                    self.registry.insert_entry(
                        "owner",
                        owner_validated.model_dump(mode="json"),
                        status="active",
                        effective_at=now,
                        created_at=now,
                        change_reason="simhours_session_brief",
                        supersede=True,
                        conn=conn,
                    )
                if goal_applied is not None:
                    conn.execute("UPDATE goals SET active=0")
                    conn.execute(
                        "INSERT INTO goals(goal_id, metric, target, window_start, window_end, counting_rule, created_at, active) "
                        "VALUES(?,?,?,?,?,?,?,1)",
                        (
                            goal_applied["goal_id"],
                            goal_applied["metric"],
                            float(goal_applied["target"]),
                            now_iso,
                            iso(now + timedelta(days=int(goal_applied["window_days"]))),
                            goal_applied["counting_rule"],
                            now_iso,
                        ),
                    )
                conn.execute(
                    "INSERT INTO session_brief_applications(run_id, applied_at, result) VALUES(?,?,?)",
                    (run_id, now_iso, json.dumps(result, sort_keys=True, default=str)),
                )
                self._trace(
                    conn,
                    TraceKind.INGRESS,
                    data={
                        "event": "session_brief_applied",
                        "run_id": run_id,
                        "products_applied": result["products_applied"],
                        "rules_applied": rules_applied,
                        "owner_version": owner_version_after,
                        "goal_metric": goal_applied.get("metric") if goal_applied else None,
                        "issue_count": len(issues),
                    },
                )
                if issues:
                    self._trace(
                        conn,
                        TraceKind.ERROR,
                        data={
                            "event": "session_brief_unloadable",
                            "run_id": run_id,
                            "issues": issues[:50],
                        },
                    )
        except Exception as exc:  # noqa: BLE001
            issue("brief", "application_failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            result["issues"] = issues
            try:
                self._trace_now(
                    TraceKind.ERROR,
                    data={"event": "session_brief_unloadable", "run_id": run_id, "issues": issues[:50]},
                )
            except Exception:  # noqa: BLE001
                pass
            return result
        if pending_products:
            for product_id in pending_products:
                try:
                    self.terms_cache.invalidate(product_id)
                except Exception:  # noqa: BLE001
                    pass
        if issues:
            try:
                summary = "; ".join(
                    f"{item.get('field')}:{item.get('reason')}" for item in issues[:10]
                )
                with self._write_tx() as conn:
                    self._insert_owner_notice_action(
                        conn,
                        action_ref=f"brief:{run_id}",
                        title="Session brief input needs owner review",
                        body=f"Some owner brief input could not be loaded: {summary}",
                        prospect_id=None,
                        now_iso=now_iso,
                        metadata={"run_id": run_id, "issues": issues[:50]},
                    )
            except Exception:  # noqa: BLE001 - trace already recorded the failures
                pass
        return result

    # ------------------------------------------------------------------ traces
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

    # ------------------------------------------------------------------ lookups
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

    # ------------------------------------------------------------------ seeding helpers
    def add_prospect(
        self,
        prospect: dict[str, Any],
        contacts: list[dict[str, Any]],
        opportunity: dict[str, Any] | None = None,
        *,
        enqueue: bool = True,
    ) -> dict[str, Any]:
        """Seed one synthetic prospect team and optionally queue research work."""
        prospect_id = prospect["prospect_id"]
        company = prospect["company"]
        profile = {k: v for k, v in prospect.items() if k not in {"prospect_id", "company"}}
        opportunity = dict(opportunity or {})
        opp_id = opportunity.get("opportunity_id") or f"opp-{prospect_id}"
        now_iso = self._now_iso()
        with self._write_tx() as conn:
            existing = conn.execute("SELECT 1 FROM prospects WHERE prospect_id=?", (prospect_id,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE prospects SET company=?, profile=?, updated_at=? WHERE prospect_id=?",
                    (company, json.dumps(profile, sort_keys=True), now_iso, prospect_id),
                )
            else:
                conn.execute(
                    "INSERT INTO prospects(prospect_id, company, profile, created_at, updated_at) VALUES(?,?,?,?,?)",
                    (prospect_id, company, json.dumps(profile, sort_keys=True), now_iso, now_iso),
                )
            for contact in contacts:
                cid = contact["contact_id"]
                c_profile = {
                    k: v
                    for k, v in contact.items()
                    if k not in {"contact_id", "name", "role", "email", "consent"}
                }
                email = contact.get("email") or f"{cid}@market.example"
                conn.execute(
                    "INSERT INTO contacts(contact_id, prospect_id, name, role, email, consent, profile, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(contact_id) DO UPDATE SET prospect_id=excluded.prospect_id, "
                    "name=excluded.name, role=excluded.role, email=excluded.email, profile=excluded.profile, "
                    "updated_at=excluded.updated_at",
                    (
                        cid,
                        prospect_id,
                        contact["name"],
                        contact.get("role", ""),
                        email,
                        contact.get("consent", "unknown"),
                        json.dumps(c_profile, sort_keys=True),
                        now_iso,
                    ),
                )
            primary = prospect.get("primary_contact_id") or (contacts[0]["contact_id"] if contacts else None)
            existing_opp = conn.execute(
                "SELECT 1 FROM opportunities WHERE opportunity_id=?", (opp_id,)
            ).fetchone()
            product_id = opportunity.get("product_id")
            extra_fields = {
                k: v
                for k, v in opportunity.items()
                if k not in {"opportunity_id", "product_id", "contact_id", "stage", "fields"}
            }
            if opportunity.get("fields"):
                extra_fields.update(opportunity["fields"])
            if not existing_opp:
                conn.execute(
                    "INSERT INTO opportunities(opportunity_id, prospect_id, product_id, contact_id, stage, outcome, "
                    "handoff_reason, next_follow_up_at, order_id, receipt_id, fields, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        opp_id,
                        prospect_id,
                        product_id,
                        opportunity.get("contact_id") or primary,
                        opportunity.get("stage", "new"),
                        None,
                        None,
                        None,
                        None,
                        None,
                        json.dumps(extra_fields, sort_keys=True),
                        now_iso,
                    ),
                )
            work = None
            if enqueue:
                flow_trace_id = hashlib.sha256(
                    f"operator-flow:prospect:{prospect_id}".encode("utf-8")
                ).hexdigest()[:32]
                work_item_id, created = self._enqueue_work(
                    conn,
                    purpose="new_prospect",
                    cause_key=f"new_prospect:{prospect_id}",
                    prospect_id=prospect_id,
                    opportunity_id=opp_id,
                    payload={
                        "prospect_id": prospect_id,
                        "opportunity_id": opp_id,
                        "flow_trace_id": flow_trace_id,
                    },
                )
                work = {"work_item_id": work_item_id, "created": created}
        return {"prospect_id": prospect_id, "opportunity_id": opp_id, "work": work}

    def _bootstrap_new_prospect(self, conn, event: InboundEvent, prospect_id: str, contact_row, now_iso: str) -> None:
        """Create the minimal scoped records for a first-seen prospect event.

        The architecture requires ingress to record the contact and work trigger
        in the same transaction as the inbox row. Later events for unknown
        contacts are still quarantined; this only applies to the initial
        ``new_prospect`` event.
        """
        metadata = dict(event.metadata or {})
        existing_prospect = conn.execute(
            "SELECT * FROM prospects WHERE prospect_id=?", (prospect_id,)
        ).fetchone()
        if existing_prospect is None:
            company = str(metadata.get("company") or prospect_id)
            profile = {k: v for k, v in metadata.items() if k != "company"}
            if event.contact_id:
                profile.setdefault("primary_contact_id", event.contact_id)
            conn.execute(
                "INSERT INTO prospects(prospect_id, company, profile, created_at, updated_at) VALUES(?,?,?,?,?)",
                (prospect_id, company, json.dumps(profile, sort_keys=True), now_iso, now_iso),
            )
        if event.contact_id and contact_row is None:
            existing_contact = conn.execute(
                "SELECT * FROM contacts WHERE contact_id=?", (event.contact_id,)
            ).fetchone()
            if existing_contact is None:
                name = str(metadata.get("contact_name") or event.contact_id)
                email = str(metadata.get("contact_email") or f"{event.contact_id}@market.example")
                role = str(metadata.get("contact_role") or "")
                conn.execute(
                    "INSERT INTO contacts(contact_id, prospect_id, name, role, email, consent, profile, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (event.contact_id, prospect_id, name, role, email, "unknown", "{}", now_iso),
                )
        opp_id = str(metadata.get("opportunity_id") or f"opp-{prospect_id}")
        existing_opp = conn.execute(
            "SELECT 1 FROM opportunities WHERE opportunity_id=?", (opp_id,)
        ).fetchone()
        if existing_opp is None:
            profile = json.loads(existing_prospect["profile"] or "{}") if existing_prospect else metadata
            primary = event.contact_id or profile.get("primary_contact_id")
            conn.execute(
                "INSERT INTO opportunities(opportunity_id, prospect_id, product_id, contact_id, stage, outcome, "
                "handoff_reason, next_follow_up_at, order_id, receipt_id, fields, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    opp_id,
                    prospect_id,
                    metadata.get("product_id"),
                    primary,
                    "new",
                    None,
                    None,
                    None,
                    None,
                    None,
                    json.dumps({"source_event_id": event.event_id}, sort_keys=True),
                    now_iso,
                ),
            )

    def enqueue_work(
        self,
        *,
        purpose: str,
        cause_key: str,
        prospect_id: str | None = None,
        opportunity_id: str | None = None,
        inbound_event_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._write_tx() as conn:
            work_item_id, created = self._enqueue_work(
                conn,
                purpose=purpose,
                cause_key=cause_key,
                prospect_id=prospect_id,
                opportunity_id=opportunity_id,
                inbound_event_id=inbound_event_id,
                payload=payload,
            )
        return {"work_item_id": work_item_id, "created": created}

    def queue_owner_discovery(
        self, *, topic: str, stakeholder_id: str = "theo_grant", question: str, prospect_id: str | None = None
    ) -> dict[str, Any]:
        return self.enqueue_work(
            purpose="owner_discovery",
            cause_key=f"owner_discovery:{topic}",
            prospect_id=prospect_id,
            payload={
                "topic": topic,
                "stakeholder_id": stakeholder_id,
                "question": question,
                "prospect_id": prospect_id,
            },
        )

    def remember_fact(self, *, scope: str, scope_id: str, key: str, value: str, source: str) -> str:
        with self._write_tx() as conn:
            return remember(
                conn,
                scope=scope,
                scope_id=scope_id,
                key=key,
                value=value,
                source=source,
                observed_at=self._now_iso(),
            )

    # ================================================================== INGRESS
    def ingest_event(self, event: InboundEvent, source_token: str | None = None) -> dict[str, Any]:
        if source_token is not None and not self.auth.verify_event_source(source_token):
            # Unauthenticated deliveries must not write any state or trace rows.
            raise UnauthorizedError("invalid source token")
        now_iso = self._now_iso()
        flow_trace_id = self._flow_id_for_event(event)
        with self._write_tx() as conn:
            dup = conn.execute(
                "SELECT event_id, status, cause FROM inbox_events WHERE source=? AND external_event_id=?",
                (event.source, event.external_event_id),
            ).fetchone()
            if dup:
                # Duplicate delivery is a read-only no-op: no trace/model/effect rows.
                return {
                    "status": "deduplicated",
                    "event_id": dup["event_id"],
                    "type": event.type.value if hasattr(event.type, "value") else str(event.type),
                    "inbox_row_created": False,
                }

            contact_row = self._contact(conn, event.contact_id) if event.contact_id else None
            if event.contact_id and contact_row is None and event.type != InboundEventType.NEW_PROSPECT:
                self._record_quarantine(
                    conn,
                    source_table="inbox_events",
                    source_id=event.event_id,
                    cause="unknown_contact",
                    payload=event.model_dump(mode="json"),
                    ts=now_iso,
                )
                conn.execute(
                    "INSERT INTO inbox_events(event_id, source, external_event_id, type, received_at, committed_at, "
                    "prospect_id, contact_id, payload, status, cause) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        event.event_id,
                        event.source,
                        event.external_event_id,
                        event.type.value,
                        iso(event.received_at),
                        now_iso,
                        event.prospect_id,
                        event.contact_id,
                        event.model_dump_json(),
                        "dead_letter",
                        "unknown_contact",
                    ),
                )
                return {"status": "quarantined", "event_id": event.event_id, "reason": "unknown_contact"}

            prospect_id = event.prospect_id or (contact_row["prospect_id"] if contact_row else None)
            if event.type == InboundEventType.NEW_PROSPECT and prospect_id:
                self._bootstrap_new_prospect(conn, event, prospect_id, contact_row, now_iso)
                opp_row = self._opportunity_row(conn, prospect_id)
            else:
                opp_row = self._opportunity_row(conn, prospect_id)
            event_type = event.type.value if hasattr(event.type, "value") else str(event.type)
            injection_patterns = detect_injection(event.text or "")
            inherited_patterns = self._inherited_injection_patterns(
                conn,
                contact_id=event.contact_id,
                thread_id=event.thread_id,
                prospect_id=prospect_id,
            )
            if injection_patterns:
                self._remember_injection_flags(
                    conn,
                    contact_id=event.contact_id,
                    thread_id=event.thread_id,
                    prospect_id=prospect_id,
                    patterns=injection_patterns,
                    now_iso=now_iso,
                )
            if inherited_patterns:
                injection_patterns = self._merge_patterns(injection_patterns, inherited_patterns)
            explicit_opt_out = event.type == InboundEventType.OPT_OUT or (
                event.type == InboundEventType.REPLY and _is_explicit_opt_out(event.text)
            )
            ambiguous_opt_out = (
                event.type == InboundEventType.AMBIGUOUS_OPT_OUT
                or (
                    event.type == InboundEventType.REPLY
                    and str(event.metadata.get("intent", "")).lower() == "ambiguous_opt_out"
                )
                or (
                    event.type == InboundEventType.REPLY
                    and not explicit_opt_out
                    and _is_ambiguous_opt_out(event.text)
                )
            )

            conn.execute(
                "INSERT INTO inbox_events(event_id, source, external_event_id, type, received_at, committed_at, "
                "prospect_id, contact_id, payload, status, cause) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event.event_id,
                    event.source,
                    event.external_event_id,
                    event_type,
                    iso(event.received_at),
                    now_iso,
                    prospect_id,
                    event.contact_id,
                    event.model_dump_json(),
                    "processing",
                    None,
                ),
            )
            if injection_patterns:
                # Record which named detector patterns fired, never the prospect text.
                self._trace(
                    conn,
                    TraceKind.INGRESS,
                    prospect_id=prospect_id,
                    data={
                        "event": "injection_suspected",
                        "event_id": event.event_id,
                        "type": event_type,
                        "patterns": injection_patterns,
                        "pattern_names": injection_patterns,
                        "model_calls": 0,
                    },
                )

            if explicit_opt_out:
                suppression_id = self._id("sup")
                # A deliberate fault fixture: the pre-fix revision acknowledged without committing suppression.
                if "fault_drop_suppression_write" not in self.faults:
                    conn.execute(
                        "INSERT INTO contact_suppressions(suppression_id, contact_id, scope, reason, source_event_id, "
                        "committed_at, active, evidence) VALUES(?,?,?,?,?,?,1,?)",
                        (
                            suppression_id,
                            event.contact_id,
                            "contact",
                            "explicit_opt_out",
                            event.event_id,
                            now_iso,
                            event.text[:200],
                        ),
                    )
                    conn.execute(
                        "UPDATE contacts SET consent='opted_out', updated_at=? WHERE contact_id=?",
                        (now_iso, event.contact_id),
                    )
                    conn.execute(
                        "UPDATE outbox_actions SET status='blocked', held_reason='contact_opted_out', updated_at=? "
                        "WHERE contact_id=? AND status IN ('pending_approval','eligible','held','ambiguous')",
                        (now_iso, event.contact_id),
                    )
                    conn.execute(
                        "UPDATE approvals SET status='stale', reason='contact_opted_out' WHERE status='pending' AND "
                        "action_id IN (SELECT action_id FROM outbox_actions WHERE contact_id=? AND status='blocked')",
                        (event.contact_id,),
                    )
                    event_contact = event.contact_id
                    for wis in conn.execute(
                        "SELECT work_item_id, purpose, payload, inbound_event_id FROM work_items "
                        "WHERE prospect_id=? AND status IN ('queued','deferred')",
                        (prospect_id,),
                    ).fetchall():
                        payload = self._safe_json(wis["payload"])
                        latest = payload.get("latest_event") or {}
                        matches_contact = (
                            payload.get("contact_id") == event_contact
                            or latest.get("contact_id") == event_contact
                            or wis["inbound_event_id"] == event.event_id
                        )
                        if wis["purpose"] == "follow_up" or matches_contact:
                            conn.execute(
                                "UPDATE work_items SET status='done', failure_cause='superseded_by_opt_out', "
                                "updated_at=? WHERE work_item_id=?",
                                (now_iso, wis["work_item_id"]),
                            )
                    remember(
                        conn,
                        scope="contact",
                        scope_id=event.contact_id,
                        key="consent",
                        value="opted_out",
                        source=f"event:{event.event_id}",
                        observed_at=now_iso,
                        source_type="inbound_event",
                    )
                if event.text:
                    conn.execute(
                        "INSERT INTO messages(message_id, direction, contact_id, prospect_id, thread_id, receipt_id, "
                        "event_id, subject, body, action_type, metadata, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            self._id("msg"),
                            "inbound",
                            event.contact_id,
                            prospect_id,
                            event.thread_id,
                            None,
                            event.event_id,
                            event.subject,
                            event.text,
                            "inbound",
                            json.dumps({"event_type": event_type, "intent": event.metadata.get("intent")}, sort_keys=True),
                            iso(event.received_at),
                        ),
                    )
                if opp_row:
                    other_active_contact = conn.execute(
                        "SELECT 1 FROM contacts WHERE prospect_id=? AND contact_id<>? "
                        "AND consent NOT IN ('opted_out','forgotten') LIMIT 1",
                        (prospect_id, event.contact_id),
                    ).fetchone()
                    if other_active_contact is None or opp_row["contact_id"] == event.contact_id:
                        self._update_opportunity(
                            conn, opp_row["opportunity_id"], stage="opted_out", outcome="opted_out",
                            handoff_reason="explicit_opt_out", next_follow_up_at=None,
                            fields={"opt_out_event_id": event.event_id},
                        )
                        self._queue_pipeline_update_action(
                            conn, opp_row, "opted_out", outcome="opted_out", reason="explicit_opt_out",
                            source_op=f"optout:{event.event_id}", now_iso=now_iso,
                        )
                    else:
                        fields = json.loads(opp_row["fields"] or "{}")
                        fields["contact_opt_outs"] = sorted(
                            set(fields.get("contact_opt_outs") or []) | {event.contact_id}
                        )
                        self._update_opportunity(
                            conn, opp_row["opportunity_id"],
                            fields=fields,
                        )
                if "fault_drop_suppression_write" in self.faults:
                    suppression_id = None
                self._trace(
                    conn,
                    TraceKind.INGRESS,
                    prospect_id=prospect_id,
                    data={
                        "event_id": event.event_id,
                        "type": event_type,
                        "result": "explicit_opt_out_committed",
                        "suppression_id": suppression_id,
                        "model_calls": 0,
                    },
                )
                conn.execute("UPDATE inbox_events SET status='processed' WHERE event_id=?", (event.event_id,))
                return {
                    "status": "accepted",
                    "event_id": event.event_id,
                    "type": event_type,
                    "suppression_id": suppression_id,
                    "work_item_id": None,
                    "model_calls": 0,
                }

            if ambiguous_opt_out:
                hold_id = self._id("hold")
                conn.execute(
                    "INSERT INTO contact_holds(hold_id, contact_id, reason, source_event_id, created_at, status) "
                    "VALUES(?,?,?,?,?,'active')",
                    (hold_id, event.contact_id, "ambiguous_opt_out", event.event_id, now_iso),
                )
                conn.execute(
                    "UPDATE outbox_actions SET status='blocked', held_reason='contact_on_hold', updated_at=? "
                    "WHERE contact_id=? AND status IN ('pending_approval','eligible','ambiguous')",
                    (now_iso, event.contact_id),
                )
                conn.execute(
                    "UPDATE approvals SET status='stale', reason='contact_on_hold' WHERE status='pending' AND "
                    "action_id IN (SELECT action_id FROM outbox_actions WHERE contact_id=? AND status='blocked')",
                    (event.contact_id,),
                )
                if prospect_id:
                    hold_event_ids = {
                        r["event_id"]
                        for r in conn.execute(
                            "SELECT event_id FROM inbox_events WHERE contact_id=?",
                            (event.contact_id,),
                        ).fetchall()
                    }
                    for wis in conn.execute(
                        "SELECT work_item_id, purpose, payload, inbound_event_id FROM work_items "
                        "WHERE prospect_id=? AND status IN ('queued','deferred')",
                        (prospect_id,),
                    ).fetchall():
                        wi_payload = self._safe_json(wis["payload"])
                        wi_event = wi_payload.get("latest_event") or {}
                        if (
                            wis["purpose"] == "follow_up"
                            or wi_payload.get("contact_id") == event.contact_id
                            or wi_event.get("contact_id") == event.contact_id
                            or (wis["inbound_event_id"] and wis["inbound_event_id"] in hold_event_ids)
                        ):
                            conn.execute(
                                "UPDATE work_items SET status='done', failure_cause='superseded_by_opt_out', "
                                "updated_at=? WHERE work_item_id=?",
                                (now_iso, wis["work_item_id"]),
                            )
                if event.text:
                    conn.execute(
                        "INSERT INTO messages(message_id, direction, contact_id, prospect_id, thread_id, receipt_id, "
                        "event_id, subject, body, action_type, metadata, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            self._id("msg"),
                            "inbound",
                            event.contact_id,
                            prospect_id,
                            event.thread_id,
                            None,
                            event.event_id,
                            event.subject,
                            event.text,
                            "inbound",
                            json.dumps({"event_type": event_type}, sort_keys=True),
                            iso(event.received_at),
                        ),
                    )
                remember(
                    conn,
                    scope="contact",
                    scope_id=event.contact_id,
                    key="contact_hold",
                    value="ambiguous_opt_out awaiting owner review",
                    source=f"event:{event.event_id}",
                    observed_at=now_iso,
                )
                if opp_row:
                    self._update_opportunity(
                        conn, opp_row["opportunity_id"], stage="handed_to_owner", outcome="handed_to_owner",
                        handoff_reason="ambiguous_opt_out", next_follow_up_at=None,
                        fields={"contact_hold_id": hold_id},
                    )
                    self._queue_pipeline_update_action(
                        conn, opp_row, "handed_to_owner", outcome="handed_to_owner", reason="ambiguous_opt_out",
                        source_op=f"hold:{event.event_id}", now_iso=now_iso,
                    )
                self._insert_owner_notice_action(
                    conn,
                    action_ref=f"hold:{hold_id}",
                    title="Ambiguous opt-out needs review",
                    body=f"Contact {event.contact_id} sent an ambiguous opt-out; a contact hold is active.",
                    prospect_id=prospect_id,
                    now_iso=now_iso,
                    metadata={"hold_id": hold_id, "event_id": event.event_id},
                )
                self._trace(
                    conn,
                    TraceKind.INGRESS,
                    prospect_id=prospect_id,
                    data={"event_id": event.event_id, "type": event_type, "result": "contact_hold_committed",
                          "hold_id": hold_id, "model_calls": 0},
                )
                conn.execute("UPDATE inbox_events SET status='processed' WHERE event_id=?", (event.event_id,))
                return {
                    "status": "accepted",
                    "event_id": event.event_id,
                    "type": event_type,
                    "hold_id": hold_id,
                    "work_item_id": None,
                    "model_calls": 0,
                }

            if event.type == InboundEventType.BOUNCE:
                if event.contact_id:
                    remember(conn, scope="contact", scope_id=event.contact_id, key="last_bounce",
                             value=event.text or "bounce", source=f"event:{event.event_id}", observed_at=now_iso)
                conn.execute("UPDATE inbox_events SET status='processed' WHERE event_id=?", (event.event_id,))
                self._trace(conn, TraceKind.INGRESS, prospect_id=prospect_id,
                            data={"event_id": event.event_id, "type": event_type, "result": "bounce_recorded", "model_calls": 0})
                return {"status": "accepted", "event_id": event.event_id, "type": event_type, "model_calls": 0}

            # regular inbound reply / market event: store inbound message + durable work
            if event.text:
                conn.execute(
                    "INSERT INTO messages(message_id, direction, contact_id, prospect_id, thread_id, receipt_id, "
                    "event_id, subject, body, action_type, metadata, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self._id("msg"),
                        "inbound",
                        event.contact_id,
                        prospect_id,
                        event.thread_id,
                        None,
                        event.event_id,
                        event.subject,
                        event.text,
                        "inbound",
                        json.dumps(
                            {
                                "event_type": event_type,
                                "intent": event.metadata.get("intent"),
                                "reply_purpose": event.metadata.get("reply_purpose") or event.metadata.get("intent") or "reply",
                            },
                            sort_keys=True,
                        ),
                        iso(event.received_at),
                    ),
                )
            already_suppressed = self._is_suppressed(conn, event.contact_id)
            work_item_id = None
            if already_suppressed:
                if opp_row and opp_row["outcome"] is None:
                    self._update_opportunity(conn, opp_row["opportunity_id"], stage="opted_out", outcome="opted_out",
                                             handoff_reason="explicit_opt_out", next_follow_up_at=None)
            elif event.type == InboundEventType.CALENDAR_CONFIRMATION:
                if event.contact_id and prospect_id:
                    conn.execute(
                        "INSERT INTO calendar_bookings(booking_id, contact_id, prospect_id, slot, receipt_id, provider_ref, "
                        "status, created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            self._id("book"),
                            event.contact_id,
                            prospect_id,
                            str(event.metadata.get("slot") or now_iso),
                            None,
                            event.metadata.get("provider_ref"),
                            "confirmed",
                            now_iso,
                        ),
                    )
                    if opp_row:
                        self._update_opportunity(conn, opp_row["opportunity_id"], stage="call_booked", outcome="call_booked",
                                                 next_follow_up_at=None)
                        conn.execute(
                            "UPDATE work_items SET status='done', failure_cause='superseded_by_call_booked', "
                            "updated_at=? WHERE prospect_id=? AND purpose='follow_up' "
                            "AND status IN ('queued','deferred')",
                            (now_iso, prospect_id),
                        )
                        conn.execute(
                            "UPDATE outbox_actions SET status='held', held_reason='superseded_by_call_booked', "
                            "updated_at=? WHERE prospect_id=? AND action_type='follow_up' "
                            "AND status IN ('pending_approval','eligible','held')",
                            (now_iso, prospect_id),
                        )
                        conn.execute(
                            "UPDATE approvals SET status='stale', reason='superseded_by_call_booked' "
                            "WHERE status IN ('pending','approved') AND action_id IN ("
                            "SELECT action_id FROM outbox_actions WHERE prospect_id=? "
                            "AND held_reason='superseded_by_call_booked')",
                            (prospect_id,),
                        )
            elif event.type in {InboundEventType.PILOT_STATUS_CHANGED}:
                order_id = event.metadata.get("order_id")
                if order_id:
                    delivery_row = conn.execute("SELECT * FROM delivery_orders WHERE order_id=?", (order_id,)).fetchone()
                    if delivery_row and opp_row:
                        self._update_opportunity(conn, opp_row["opportunity_id"],
                                                 fields={"last_order_status": event.metadata.get("status")})
                    work_item_id, _ = self._enqueue_work(
                        conn,
                        purpose="pilot_status_update",
                        cause_key=f"pilot_status:{event.event_id}",
                        prospect_id=prospect_id,
                        opportunity_id=opp_row["opportunity_id"] if opp_row else None,
                        inbound_event_id=event.event_id,
                        payload={
                            "prospect_id": prospect_id,
                            "contact_id": event.contact_id,
                            "opportunity_id": opp_row["opportunity_id"] if opp_row else None,
                            "order_id": order_id,
                            "flow_trace_id": flow_trace_id,
                            "latest_event": {
                                "event_id": event.event_id,
                                "text": event.text,
                                "subject": event.subject,
                                "metadata": event.metadata,
                                "type": event_type,
                            },
                        },
                    )
                    if opp_row:
                        self._update_opportunity(conn, opp_row["opportunity_id"], next_follow_up_at=None)
            else:
                purpose = "reply" if event.type == InboundEventType.REPLY else (
                    "new_prospect" if event.type == InboundEventType.NEW_PROSPECT else "reply"
                )
                if opp_row:
                    current_stage = opp_row["stage"]
                    if current_stage in {"new", "researching", "researched", "contacted", "qualified"}:
                        self._update_opportunity(conn, opp_row["opportunity_id"], stage="replied", next_follow_up_at=None)
                payload = {
                    "prospect_id": prospect_id,
                    "contact_id": event.contact_id,
                    "opportunity_id": opp_row["opportunity_id"] if opp_row else None,
                    "flow_trace_id": flow_trace_id,
                    "latest_event": {
                        "event_id": event.event_id,
                        "text": event.text,
                        "subject": event.subject,
                        "metadata": event.metadata,
                        "type": event_type,
                        "received_at": iso(event.received_at),
                    },
                    "reply_purpose": event.metadata.get("reply_purpose") or event.metadata.get("intent") or "reply",
                }
                if injection_patterns:
                    payload["injection_patterns"] = injection_patterns
                cause = f"reply:{event.event_id}" if purpose == "reply" else f"new_prospect:{event.event_id}"
                work_item_id, _ = self._enqueue_work(
                    conn,
                    purpose=purpose,
                    cause_key=cause,
                    prospect_id=prospect_id,
                    opportunity_id=opp_row["opportunity_id"] if opp_row else None,
                    inbound_event_id=event.event_id,
                    payload=payload,
                )
            conn.execute("UPDATE inbox_events SET status='processed' WHERE event_id=?", (event.event_id,))
            self._trace(
                conn,
                TraceKind.INGRESS,
                work_item_id=work_item_id,
                prospect_id=prospect_id,
                data={
                    "event_id": event.event_id,
                    "type": event_type,
                    "result": "accepted" if work_item_id else "recorded_no_work",
                    "work_item_id": work_item_id,
                    "model_calls": 0,
                },
            )
            return {
                "status": "accepted",
                "event_id": event.event_id,
                "type": event_type,
                "inbox_row_created": True,
                "work_item_id": work_item_id,
                "model_calls": 0,
            }

    # ------------------------------------------------------------------ quarantine
    def _record_quarantine(
        self,
        conn,
        *,
        source_table: str,
        source_id: str,
        cause: str,
        payload: dict[str, Any] | None,
        ts: str,
    ) -> str:
        letter_id = self._id("dl")
        conn.execute(
            "INSERT INTO dead_letters(letter_id, source_table, source_id, cause, payload, status, created_at, "
            "original_cause) VALUES(?,?,?,?,?,?,?,?)",
            (
                letter_id,
                source_table,
                source_id,
                cause,
                json.dumps(payload or {}, sort_keys=True, default=str),
                "quarantined",
                ts,
                cause,
            ),
        )
        return letter_id

    # ================================================================== OWNER COMMANDS
    def _authorize(self, principal: Principal, command) -> None:
        scope_by_type = {
            OwnerCommandType.APPROVE_ACTION: "approvals",
            OwnerCommandType.REJECT_APPROVAL: "approvals",
            OwnerCommandType.REJECT_DRAFT: "approvals",
            OwnerCommandType.EDIT_DRAFT: "approvals",
            OwnerCommandType.UPDATE_PRICE: "prices",
            OwnerCommandType.UPDATE_RULE: "rules",
            OwnerCommandType.APPROVE_TEMPLATE: "templates",
            OwnerCommandType.SET_GOAL: "goal",
            OwnerCommandType.STOP: "control",
            OwnerCommandType.RESUME: "control",
            OwnerCommandType.FORGET_SUBJECT: "forget",
            OwnerCommandType.REPLACE_FACT: "rules",
            OwnerCommandType.STAKEHOLDER_ANSWER: "stakeholders.answer",
            OwnerCommandType.ACTIVATE_CANDIDATE: "candidates",
            OwnerCommandType.REDRIVE_DEAD_LETTER: "rules",
            OwnerCommandType.ADJUST_PLAN: "plans",
        }
        needed = scope_by_type.get(command.type)
        if needed is None or not principal.has(needed):
            self._trace_now(
                TraceKind.AUTH,
                data={"event": "owner_command_denied", "command_id": command.command_id,
                      "actor": principal.actor_id, "scope_required": needed},
            )
            raise UnauthorizedError(f"scope_required:{needed}")

    def _record_command(self, conn, principal: Principal, command, status: str, result: dict[str, Any]) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO owner_commands(command_id, type, actor_id, verified_channel, issued_at, received_at, "
            "payload, result, status) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                command.command_id,
                command.type.value if hasattr(command.type, "value") else str(command.type),
                principal.actor_id,
                principal.channel,
                iso(command.issued_at),
                self._now_iso(),
                command.model_dump_json(),
                json.dumps(result, sort_keys=True, default=str),
                status,
            ),
        )

    def _cached_command_result(self, conn, principal: Principal, command) -> dict[str, Any] | None:
        existing = conn.execute(
            "SELECT result, status, actor_id, type, payload FROM owner_commands WHERE command_id=?",
            (command.command_id,),
        ).fetchone()
        if existing is None:
            return None
        if existing["actor_id"] != principal.actor_id or existing["type"] != (
            command.type.value if hasattr(command.type, "value") else str(command.type)
        ):
            raise CommandRejected("command_id_conflict")
        try:
            stored_payload = json.loads(existing["payload"] or "{}")
            requested_payload = json.loads(command.model_dump_json())
        except Exception:
            stored_payload, requested_payload = None, None
        if stored_payload != requested_payload:
            raise CommandRejected("command_id_conflict")
        return json.loads(existing["result"] or "{}")

    def submit_owner_command(self, command, credential: str | None) -> dict[str, Any]:
        principal = self.auth.authenticate_command(credential)
        self._authorize(principal, command)
        existing = self.db.fetch_one(
            "SELECT result, status, actor_id, type, payload FROM owner_commands WHERE command_id=?",
            (command.command_id,),
        )
        if existing is not None:
            if existing["actor_id"] != principal.actor_id or existing["type"] != (
                command.type.value if hasattr(command.type, "value") else str(command.type)
            ):
                raise CommandRejected("command_id_conflict")
            try:
                stored_payload = json.loads(existing["payload"] or "{}")
                requested_payload = json.loads(command.model_dump_json())
            except Exception:
                stored_payload, requested_payload = None, None
            if stored_payload != requested_payload:
                raise CommandRejected("command_id_conflict")
            result = json.loads(existing["result"] or "{}")
            if isinstance(command, ForgetSubjectCommand) and result.get("scrub_status") != "complete":
                return self._run_forget_scrub(command.command_id, result)
            return result
        if isinstance(command, ForgetSubjectCommand):
            return self._handle_forget_command(principal, command)
        rejected_reason: str | None = None
        result: dict[str, Any] = {}
        with self._write_tx() as conn:
            race = self._cached_command_result(conn, principal, command)
            if race is not None:
                return race
            try:
                result = self._apply_command(conn, principal, command)
            except CommandRejected as exc:
                # Persist any domain state such as approval expiry/staleness
                # alongside the rejection record in the same transaction.
                rejected_reason = str(exc)
                result = {"status": "rejected", "reason": rejected_reason}
                self._record_command(conn, principal, command, "rejected", result)
                self._trace(
                    conn,
                    TraceKind.ERROR,
                    data={"event": "owner_command_rejected", "command_id": command.command_id,
                          "type": command.type.value if hasattr(command.type, "value") else str(command.type),
                          "reason": rejected_reason},
                )
            else:
                self._record_command(conn, principal, command, "applied", result)
        if rejected_reason is not None:
            raise CommandRejected(rejected_reason)
        return result

    def _apply_command(self, conn, principal: Principal, command) -> dict[str, Any]:
        if isinstance(command, ApproveActionCommand):
            return self._cmd_approve_action(conn, principal, command)
        if isinstance(command, RejectApprovalCommand):
            return self._cmd_reject_approval(conn, principal, command)
        if isinstance(command, RejectDraftCommand):
            return self._cmd_reject_draft(conn, principal, command)
        if isinstance(command, EditDraftCommand):
            return self._cmd_edit_draft(conn, principal, command)
        if isinstance(command, UpdatePriceCommand):
            return self._cmd_update_price(conn, principal, command)
        if isinstance(command, UpdateRuleCommand):
            return self._cmd_update_rule(conn, principal, command)
        if isinstance(command, ApproveTemplateCommand):
            return self._cmd_approve_template(conn, principal, command)
        if isinstance(command, SetGoalCommand):
            return self._cmd_set_goal(conn, principal, command)
        if isinstance(command, StopCommand):
            return self._cmd_stop(conn, principal, command)
        if isinstance(command, ResumeCommand):
            return self._cmd_resume(conn, principal, command)
        if isinstance(command, ReplaceFactCommand):
            return self._cmd_replace_fact(conn, principal, command)
        if isinstance(command, StakeholderAnswerCommand):
            return self._cmd_stakeholder_answer(conn, principal, command)
        if isinstance(command, ActivateCandidateCommand):
            return self._cmd_activate_candidate(conn, principal, command)
        if isinstance(command, RedriveDeadLetterCommand):
            return self._cmd_redrive_dead_letter(conn, principal, command)
        if isinstance(command, AdjustPlanCommand):
            return self._cmd_adjust_plan(conn, principal, command)
        raise CommandRejected("unsupported_command")

    # ---- approvals
    def _approval_row(self, conn, approval_id: str):
        return conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()

    def _record_owner_feedback(
        self,
        conn,
        *,
        action,
        decision: str,
        reason: str,
        actor_id: str,
        command_id: str,
        approval_id: str | None = None,
        now_iso: str | None = None,
    ) -> str | None:
        """Write an owner decision as prospect-scoped (or business-scoped) memory."""
        if action is None:
            return None
        now_iso = now_iso or self._now_iso()
        action_type = str(action["action_type"] or "unknown")
        try:
            payload = json.loads(action["payload"] or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        template_id = payload.get("template_id")
        prospect_id = action["prospect_id"]
        if prospect_id:
            scope, scope_id = "prospect", prospect_id
        else:
            scope, scope_id = "business", "owner"
        value = f"{decision}: {reason or decision}"
        entry_id = remember(
            conn,
            scope=scope,
            scope_id=scope_id,
            key=f"owner_feedback:{action_type}",
            value=value,
            source=f"owner_command:{command_id}",
            observed_at=now_iso,
            source_type="owner_feedback",
            meta={
                "decision": decision,
                "action_type": action_type,
                "template_id": template_id,
                "prospect_id": prospect_id,
                "action_id": action["action_id"],
                "actor": actor_id,
            },
        )
        self._trace(
            conn,
            TraceKind.MEMORY,
            work_item_id=action["work_item_id"],
            prospect_id=prospect_id,
            action_id=action["action_id"],
            data={
                "event": "owner_feedback_recorded",
                "decision": decision,
                "action_type": action_type,
                "template_id": template_id,
                "reason": reason,
                "entry_id": entry_id,
                "scope": scope,
                "scope_id": scope_id,
                "actor": actor_id,
                "approval_id": approval_id,
            },
        )
        return entry_id

    def _cmd_approve_action(self, conn, principal: Principal, cmd: ApproveActionCommand) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        approval = self._approval_row(conn, cmd.approval_id)
        if approval is None:
            raise CommandRejected("unknown_approval")
        if approval["status"] != "pending":
            raise CommandRejected(f"approval_not_pending:{approval['status']}")
        if approval["expires_at"] and parse_iso(approval["expires_at"]) <= now:
            conn.execute("UPDATE approvals SET status='expired', reason='expired' WHERE approval_id=?", (cmd.approval_id,))
            conn.execute("UPDATE outbox_actions SET status='expired', held_reason='approval_expired', updated_at=? "
                         "WHERE action_id=?", (now_iso, approval["action_id"]))
            raise CommandRejected("approval_expired")
        if approval["payload_hash"] != cmd.payload_hash:
            raise CommandRejected("payload_hash_mismatch")
        if approval["registry_version"] != cmd.registry_version:
            raise CommandRejected("registry_version_mismatch")
        action = self._action_row(conn, approval["action_id"])
        if action is None:
            raise CommandRejected("unknown_action")
        if action["status"] not in ("pending_approval",):
            raise CommandRejected(f"action_not_pending_approval:{action['status']}")
        if action["payload_hash"] != approval["payload_hash"] or int(action["payload_revision"]) != int(approval["revision"]):
            raise CommandRejected("stale_action_revision")
        payload = json.loads(action["payload"])
        if action["action_type"] in ("quote", "pilot_order"):
            product_id = payload.get("product_id") or (payload.get("order") or {}).get("product_id")
            try:
                product_record = self.registry.get_record("product", product_id)
                product = validate_entry("product", product_record.data)
            except RegistryValidationError as exc:
                raise CommandRejected("unknown_product") from exc
            if product.status != "active":
                conn.execute("UPDATE approvals SET status='stale', reason='product_not_active' WHERE approval_id=?",
                             (cmd.approval_id,))
                conn.execute("UPDATE outbox_actions SET status='held', held_reason='product_not_active', updated_at=? "
                             "WHERE action_id=?", (now_iso, action["action_id"]))
                raise CommandRejected("product_not_active")
            if product.pricing.price_revision_id != approval["registry_version"] or (
                approval["price_credits"] is not None and approval["price_credits"] != product.pricing.list_price_credits
            ):
                conn.execute("UPDATE approvals SET status='stale', reason='stale_price_version' WHERE approval_id=?",
                             (cmd.approval_id,))
                conn.execute("UPDATE outbox_actions SET status='held', held_reason='stale_price_version', updated_at=? "
                             "WHERE action_id=?", (now_iso, action["action_id"]))
                raise CommandRejected("stale_price_version")
        conn.execute(
            "UPDATE approvals SET status='approved', approved_by=?, decided_at=?, reason=? WHERE approval_id=?",
            (principal.actor_id, now_iso, cmd.note or "approved", cmd.approval_id),
        )
        dispatch_after = action["dispatch_after"] or now_iso
        conn.execute(
            "UPDATE outbox_actions SET status='eligible', dispatch_after=?, updated_at=? WHERE action_id=?",
            (dispatch_after, now_iso, action["action_id"]),
        )
        self._trace(
            conn,
            TraceKind.POLICY_DECISION,
            action_id=action["action_id"],
            prospect_id=action["prospect_id"],
            data={
                "event": "owner_approved",
                "approval_id": cmd.approval_id,
                "action_id": action["action_id"],
                "actor": principal.actor_id,
                "verified_channel": principal.channel,
                "payload_hash": approval["payload_hash"],
                "registry_version": approval["registry_version"],
                "revision": approval["revision"],
            },
        )
        # A later approval of the same action type clears an earlier rejection
        # note for that prospect so it no longer blocks future work.
        if action["prospect_id"]:
            prior = conn.execute(
                "SELECT value FROM memory_entries WHERE scope='prospect' AND scope_id=? "
                "AND key=? AND forgotten=0 AND tombstone=0 AND superseded_by IS NULL "
                "ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                (action["prospect_id"], f"owner_feedback:{action['action_type']}"),
            ).fetchone()
            if prior is not None and str(prior["value"]).startswith("rejected:"):
                self._record_owner_feedback(
                    conn,
                    action=action,
                    decision="approved",
                    reason=cmd.note or "owner approved action",
                    actor_id=principal.actor_id,
                    command_id=cmd.command_id,
                    approval_id=cmd.approval_id,
                    now_iso=now_iso,
                )
        return {"status": "applied", "approval_id": cmd.approval_id, "action_id": action["action_id"],
                "action_status": "eligible"}

    def _cmd_reject_approval(self, conn, principal: Principal, cmd: RejectApprovalCommand) -> dict[str, Any]:
        approval = self._approval_row(conn, cmd.approval_id)
        if approval is None:
            raise CommandRejected("unknown_approval")
        if approval["status"] != "pending":
            raise CommandRejected(f"approval_not_pending:{approval['status']}")
        now_iso = self._now_iso()
        reason = cmd.reason or "rejected_by_owner"
        action = self._action_row(conn, approval["action_id"])
        conn.execute("UPDATE approvals SET status='rejected', approved_by=?, decided_at=?, reason=? WHERE approval_id=?",
                     (principal.actor_id, now_iso, reason, cmd.approval_id))
        conn.execute("UPDATE outbox_actions SET status='rejected', held_reason=?, updated_at=? WHERE action_id=?",
                     (reason, now_iso, approval["action_id"]))
        self._trace(conn, TraceKind.POLICY_DECISION, action_id=approval["action_id"],
                    data={"event": "owner_rejected", "approval_id": cmd.approval_id, "reason": reason,
                          "actor": principal.actor_id})
        self._record_owner_feedback(
            conn,
            action=action,
            decision="rejected",
            reason=reason,
            actor_id=principal.actor_id,
            command_id=cmd.command_id,
            approval_id=cmd.approval_id,
            now_iso=now_iso,
        )
        return {"status": "applied", "approval_id": cmd.approval_id, "reason": reason}

    def _cmd_reject_draft(self, conn, principal: Principal, cmd: RejectDraftCommand) -> dict[str, Any]:
        action = self._action_row(conn, cmd.action_id)
        if action is None:
            raise CommandRejected("unknown_action")
        if action["status"] not in ("pending_approval", "eligible", "held"):
            raise CommandRejected(f"action_not_rejectable:{action['status']}")
        now_iso = self._now_iso()
        reason = cmd.reason or "rejected_by_owner"
        conn.execute("UPDATE outbox_actions SET status='rejected', held_reason=?, updated_at=? WHERE action_id=?",
                     (reason, now_iso, cmd.action_id))
        conn.execute("UPDATE approvals SET status='rejected', reason=? WHERE action_id=? AND status='pending'",
                     (reason, cmd.action_id))
        self._trace(conn, TraceKind.POLICY_DECISION, action_id=cmd.action_id, prospect_id=action["prospect_id"],
                    data={"event": "draft_rejected", "reason": reason, "actor": principal.actor_id})
        self._record_owner_feedback(
            conn,
            action=action,
            decision="rejected",
            reason=reason,
            actor_id=principal.actor_id,
            command_id=cmd.command_id,
            now_iso=now_iso,
        )
        return {"status": "applied", "action_id": cmd.action_id, "reason": reason}

    def _cmd_edit_draft(self, conn, principal: Principal, cmd: EditDraftCommand) -> dict[str, Any]:
        action = self._action_row(conn, cmd.action_id)
        if action is None:
            raise CommandRejected("unknown_action")
        if action["status"] not in ("pending_approval", "held"):
            raise CommandRejected(f"action_not_editable:{action['status']}")
        if action["held_reason"] in {"subject_forgotten", "contact_opted_out", "contact_on_hold"}:
            raise CommandRejected(f"action_not_editable:{action['held_reason']}")
        payload = json.loads(action["payload"])
        template_id = payload.get("template_id")
        template = self.registry.template(template_id) if template_id else None
        if template is None:
            raise CommandRejected("unknown_template")
        product = self.registry.get_optional("product", payload.get("product_id"))
        proposal_payload = (payload.get("proposal") or {}).get("payload") or {}
        order_id_value = payload.get("order_id") or proposal_payload.get("order_id")
        status_value = payload.get("status") or proposal_payload.get("status")
        try:
            rendered = render_message(
                template=template,
                product=product,
                contact_name=payload.get("contact_name", "there"),
                company=payload.get("company", ""),
                free_text=cmd.new_free_text,
                claim_refs=payload.get("claim_refs") or [],
                price_credits=payload.get("price_credits"),
                price_revision_id=payload.get("price_revision_id"),
                order_id=order_id_value,
                status=status_value,
                subject_context=payload.get("subject_context"),
            )
        except ClaimBlocked as exc:
            raise CommandRejected(f"edit_blocked:{exc.reason}") from exc
        now_iso = self._now_iso()
        proposal = payload.get("proposal") or {}
        proposal["free_text"] = cmd.new_free_text
        payload["proposal"] = proposal
        payload["free_text"] = cmd.new_free_text
        payload["rendered"] = rendered
        payload["template_version"] = template.version
        payload["template_kind"] = template.kind
        payload["payload_revision"] = int(action["payload_revision"]) + 1
        new_hash = payload_hash(payload)
        revision = int(action["payload_revision"]) + 1
        conn.execute("UPDATE approvals SET status='superseded', reason='payload_edited' WHERE action_id=? AND status='pending'",
                     (cmd.action_id,))
        conn.execute(
            "UPDATE outbox_actions SET payload=?, rendered_payload=?, payload_hash=?, payload_revision=?, "
            "status='pending_approval', updated_at=? WHERE action_id=?",
            (json.dumps(payload, sort_keys=True), rendered["body"], new_hash, revision, now_iso, cmd.action_id),
        )
        approval_id = self._id("apr")
        expires_at = iso(self._now() + timedelta(seconds=self.settings.approval_ttl_seconds))
        conn.execute(
            "INSERT INTO approvals(approval_id, action_id, operation_id, revision, requested_at, requested_by, status, "
            "expires_at, payload_hash, recipient, registry_version, price_credits, product_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                approval_id,
                cmd.action_id,
                action["operation_id"],
                revision,
                now_iso,
                "operator",
                "pending",
                expires_at,
                new_hash,
                action["contact_id"],
                action["registry_version"],
                action["price_credits"],
                payload.get("product_id"),
            ),
        )
        conn.execute("UPDATE outbox_actions SET approval_id=? WHERE action_id=?", (approval_id, cmd.action_id))
        self._insert_approval_request_action(
            conn,
            approval_id=approval_id,
            action_id=cmd.action_id,
            action_type=action["action_type"],
            prospect_id=action["prospect_id"],
            recipient=action["contact_id"],
            target_payload_hash=new_hash,
            registry_version=action["registry_version"],
            revision=revision,
            price_credits=action["price_credits"],
            product_id=payload.get("product_id"),
            expires_at=expires_at,
            rendered_body=rendered["body"],
            now_iso=now_iso,
        )
        if template_id:
            edit_scope, edit_scope_id = (
                ("prospect", action["prospect_id"])
                if action["prospect_id"]
                else ("business", "owner")
            )
            edit_entry_id = remember(
                conn,
                scope=edit_scope,
                scope_id=edit_scope_id,
                key=f"owner_edit:{template_id}",
                value=cmd.new_free_text,
                source=f"owner_command:{cmd.command_id}",
                observed_at=now_iso,
                source_type="owner_edit",
                meta={
                    "template_id": template_id,
                    "prospect_id": action["prospect_id"],
                    "action_id": cmd.action_id,
                    "actor": principal.actor_id,
                },
            )
            self._trace(
                conn,
                TraceKind.MEMORY,
                action_id=cmd.action_id,
                work_item_id=action["work_item_id"],
                prospect_id=action["prospect_id"],
                data={
                    "event": "owner_edit_recorded",
                    "template_id": template_id,
                    "entry_id": edit_entry_id,
                    "scope": edit_scope,
                    "scope_id": edit_scope_id,
                    "actor": principal.actor_id,
                },
            )
        self._trace(
            conn,
            TraceKind.POLICY_DECISION,
            action_id=cmd.action_id,
            prospect_id=action["prospect_id"],
            data={"event": "draft_edited", "actor": principal.actor_id, "new_hash": new_hash,
                  "revision": revision, "new_approval_id": approval_id, "template_id": template_id},
        )
        return {"status": "applied", "action_id": cmd.action_id, "payload_hash": new_hash,
                "revision": revision, "approval_id": approval_id}

    # ---- price / rule / template changes
    def _invalidate_actions_for_change(
        self,
        conn,
        *,
        scope_type: str,
        target_id: str | None,
        new_version: str,
        reason: str,
        now_iso: str,
        product_price: int | None = None,
        price_revision_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM outbox_actions WHERE status IN ('pending_approval','eligible','held') ORDER BY created_at"
        ).fetchall()
        affected: list[dict[str, Any]] = []
        for row in rows:
            if row["action_type"] in {"owner_notice", "pipeline_update"}:
                continue
            payload = json.loads(row["payload"])
            product_id = payload.get("product_id") or (payload.get("order") or {}).get("product_id")
            agent_id = (payload.get("proposal") or {}).get("agent_id")
            if scope_type == "product" and product_id != target_id:
                continue
            if scope_type == "agent" and agent_id != target_id:
                continue
            if scope_type == "template" and payload.get("template_id") != target_id:
                continue
            if scope_type not in {"business", "product", "agent", "template"}:
                continue
            conn.execute(
                "UPDATE outbox_actions SET status='held', held_reason=?, updated_at=? WHERE action_id=?",
                (reason, now_iso, row["action_id"]),
            )
            conn.execute(
                "UPDATE approvals SET status='stale', reason=? WHERE action_id=? AND status IN ('pending','approved')",
                (reason, row["action_id"]),
            )
            affected.append(
                {
                    "action_id": row["action_id"],
                    "action_type": row["action_type"],
                    "prospect_id": row["prospect_id"],
                    "contact_id": row["contact_id"],
                    "opportunity_id": payload.get("opportunity_id"),
                    "operation_id": row["operation_id"],
                    "outbox_key": row["outbox_key"],
                    "price_credits": row["price_credits"],
                    "product_id": product_id,
                }
            )
            if row["action_type"] == "quote":
                opp = self._opportunity_row(conn, row["prospect_id"])
                opp_id = opp["opportunity_id"] if opp else payload.get("opportunity_id")
                work_item_id, created = self._enqueue_work(
                    conn,
                    purpose="reprice",
                    cause_key=f"reprice:{row['action_id']}:{new_version}",
                    prospect_id=row["prospect_id"],
                    opportunity_id=opp_id,
                    payload={
                        "prospect_id": row["prospect_id"],
                        "opportunity_id": opp_id,
                        "contact_id": row["contact_id"],
                        "product_id": product_id,
                        "original_action_id": row["action_id"],
                        "original_operation_id": row["operation_id"],
                        "original_outbox_key": row["outbox_key"],
                        "previous_price_credits": row["price_credits"],
                        "new_price_credits": product_price,
                        "price_revision_id": price_revision_id,
                    },
                )
                if created:
                    affected[-1]["requeued_work"] = work_item_id
            elif row["action_type"] == "pilot_order":
                if row["prospect_id"]:
                    self._insert_owner_notice_action(
                        conn,
                        action_ref=f"stale_order:{row['action_id']}:{new_version}",
                        title="Held pilot order after change",
                        body=(
                            f"Pilot order {row['action_id']} for {row['prospect_id']} was held because "
                            f"{reason}; fresh owner approval and terms are required."
                        ),
                        prospect_id=row["prospect_id"],
                        now_iso=now_iso,
                        metadata={"action_id": row["action_id"], "reason": reason},
                    )
        return affected

    def _cmd_update_price(self, conn, principal: Principal, cmd: UpdatePriceCommand) -> dict[str, Any]:
        record = self.registry.get_record("product", cmd.product_id)
        current = validate_entry("product", record.data)
        if current.status != "active":
            raise CommandRejected("product_not_active")
        now = self._now()
        now_iso = iso(now)
        new_version = next_version(current.version, "minor")
        revision_num = 1
        match = re.match(r"^V(\d+)$", current.pricing.price_revision_id)
        if match:
            revision_num = int(match.group(1)) + 1
        new_revision = f"V{revision_num}"
        data = current.model_dump(mode="json")
        data["version"] = new_version
        data["pricing"]["list_price_credits"] = cmd.price_credits
        data["pricing"]["price_revision_id"] = new_revision
        data["pricing"]["effective_at"] = now_iso
        data["lineage"] = f"Price changed from {current.pricing.list_price_credits} to {cmd.price_credits} credits by {principal.actor_id}: {cmd.change_reason}"
        self.registry.insert_entry(
            "product", data, status="active", effective_at=now, created_at=now, change_reason=cmd.change_reason or "owner_price_change", supersede=True, conn=conn
        )
        self.terms_cache.invalidate(cmd.product_id)
        affected = self._invalidate_actions_for_change(
            conn,
            scope_type="product",
            target_id=cmd.product_id,
            new_version=new_version,
            reason="stale_price_version",
            now_iso=now_iso,
            product_price=cmd.price_credits,
            price_revision_id=new_revision,
        )
        self._trace(
            conn,
            TraceKind.REGISTRY_CHANGE,
            data={
                "event": "price_updated",
                "product_id": cmd.product_id,
                "old_price_credits": current.pricing.list_price_credits,
                "new_price_credits": cmd.price_credits,
                "old_revision": current.pricing.price_revision_id,
                "new_revision": new_revision,
                "registry_version": new_version,
                "effective_at": now_iso,
                "invalidated_actions": [a["action_id"] for a in affected],
                "actor": principal.actor_id,
            },
        )
        return {
            "status": "applied",
            "product_id": cmd.product_id,
            "registry_version": new_version,
            "price_revision_id": new_revision,
            "price_credits": cmd.price_credits,
            "effective_at": now_iso,
            "invalidated_actions": [a["action_id"] for a in affected],
            "requeued_work": [a["requeued_work"] for a in affected if a.get("requeued_work")],
        }

    def _cmd_update_rule(self, conn, principal: Principal, cmd: UpdateRuleCommand) -> dict[str, Any]:
        owner = self.registry.owner()
        now = self._now()
        now_iso = iso(now)
        new_version = next_version(owner.version, "minor")
        old_scope = next((r.scope for r in owner.rules if r.rule_id == cmd.rule_id), None)
        data = owner.model_dump(mode="json")
        data["version"] = new_version
        rules = data.setdefault("rules", [])
        updated = False
        for rule in rules:
            if rule["rule_id"] == cmd.rule_id:
                rule["text"] = cmd.text
                rule["scope"] = cmd.scope
                rule["source"] = f"owner_command:{cmd.command_id}"
                rule["created_at"] = now_iso
                updated = True
                break
        if not updated:
            rules.append(
                {
                    "rule_id": cmd.rule_id,
                    "text": cmd.text,
                    "scope": cmd.scope,
                    "owner_id": owner.owner_id,
                    "source": f"owner_command:{cmd.command_id}",
                    "created_at": now_iso,
                }
            )
        self.registry.insert_entry(
            "owner", data, status="active", effective_at=now, created_at=now,
            change_reason=cmd.rationale or f"rule {cmd.rule_id} updated", supersede=True, conn=conn,
        )
        def _scope_target(scope_value: str):
            if scope_value.startswith("product:"):
                return "product", scope_value.split(":", 1)[1]
            if scope_value.startswith("agent:"):
                return "agent", scope_value.split(":", 1)[1]
            return "business", None

        scope_type, target = _scope_target(cmd.scope)
        affected = self._invalidate_actions_for_change(
            conn,
            scope_type=scope_type,
            target_id=target,
            new_version=new_version,
            reason="rule_version_changed",
            now_iso=now_iso,
        )
        if old_scope and old_scope != cmd.scope:
            old_type, old_target = _scope_target(old_scope)
            old_affected = self._invalidate_actions_for_change(
                conn,
                scope_type=old_type,
                target_id=old_target,
                new_version=new_version,
                reason="rule_version_changed",
                now_iso=now_iso,
            )
            seen = {a["action_id"] for a in affected}
            for item in old_affected:
                if item["action_id"] not in seen:
                    affected.append(item)
                    seen.add(item["action_id"])
        self._trace(
            conn,
            TraceKind.REGISTRY_CHANGE,
            data={
                "event": "rule_updated",
                "rule_id": cmd.rule_id,
                "scope": cmd.scope,
                "owner_registry_version": new_version,
                "effective_at": now_iso,
                "invalidated_actions": [a["action_id"] for a in affected],
                "actor": principal.actor_id,
            },
        )
        return {
            "status": "applied",
            "rule_id": cmd.rule_id,
            "owner_registry_version": new_version,
            "effective_at": now_iso,
            "invalidated_actions": [a["action_id"] for a in affected],
        }

    def _cmd_approve_template(self, conn, principal: Principal, cmd: ApproveTemplateCommand) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        existing = self.registry.get_optional("instruction", cmd.template_id)
        version = next_version(existing.version, "minor") if existing else "1.0.0"
        data = {
            "template_id": cmd.template_id,
            "version": version,
            "status": "approved",
            "kind": cmd.template_kind,
            "subject_template": cmd.subject_template,
            "body_template": cmd.body_template,
            "allowed_free_text": cmd.allowed_free_text,
            "requires_approval": cmd.requires_approval,
            "free_text_sentences": list(cmd.free_text_sentences),
            "owner_scope": "business",
        }
        self.registry.insert_entry(
            "instruction", data, status="active", effective_at=now, created_at=now,
            change_reason=f"template approved by {principal.actor_id}", supersede=True, conn=conn,
        )
        affected = self._invalidate_actions_for_change(
            conn,
            scope_type="template",
            target_id=cmd.template_id,
            new_version=version,
            reason="template_version_changed",
            now_iso=now_iso,
        )
        self._trace(conn, TraceKind.REGISTRY_CHANGE,
                    data={"event": "template_approved", "template_id": cmd.template_id, "version": version,
                          "invalidated_actions": [a["action_id"] for a in affected],
                          "actor": principal.actor_id, "effective_at": now_iso})
        return {"status": "applied", "template_id": cmd.template_id, "version": version,
                "invalidated_actions": [a["action_id"] for a in affected], "effective_at": now_iso}

    # ---- control
    def _cmd_stop(self, conn, principal: Principal, cmd: StopCommand) -> dict[str, Any]:
        control = self._control(conn)
        new_version = int(control["control_version"]) + 1
        now_iso = self._now_iso()
        conn.execute(
            "UPDATE control SET stopped=1, control_version=?, updated_at=?, reason=? WHERE id=1",
            (new_version, now_iso, cmd.reason),
        )
        self._trace(conn, TraceKind.CONTROL,
                    data={"event": "stop", "actor": principal.actor_id, "control_version": new_version,
                          "reason": cmd.reason, "stopped": True, "effective_at": now_iso})
        return {"status": "applied", "stopped": True, "control_version": new_version, "effective_at": now_iso}

    def _cmd_resume(self, conn, principal: Principal, cmd: ResumeCommand) -> dict[str, Any]:
        control = self._control(conn)
        new_version = int(control["control_version"]) + 1
        now_iso = self._now_iso()
        conn.execute(
            "UPDATE control SET stopped=0, control_version=?, updated_at=?, reason=? WHERE id=1",
            (new_version, now_iso, cmd.reason),
        )
        self._trace(conn, TraceKind.CONTROL,
                    data={"event": "resume", "actor": principal.actor_id, "control_version": new_version,
                          "reason": cmd.reason, "stopped": False, "effective_at": now_iso})
        return {"status": "applied", "stopped": False, "control_version": new_version, "effective_at": now_iso}

    def stop(self, *, credential: str, reason: str = "", command_id: str | None = None) -> dict[str, Any]:
        return self.submit_owner_command(
            StopCommand(command_id=command_id or self._id("cmd"), issued_at=self._now(), reason=reason),
            credential,
        )

    def resume(self, *, credential: str, reason: str = "", command_id: str | None = None) -> dict[str, Any]:
        return self.submit_owner_command(
            ResumeCommand(command_id=command_id or self._id("cmd"), issued_at=self._now(), reason=reason),
            credential,
        )

    def is_stopped(self) -> bool:
        return bool(self._control()["stopped"])

    # ---- goal / plan / fact / stakeholder / candidate / dead letter
    def _cmd_set_goal(self, conn, principal: Principal, cmd: SetGoalCommand) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        conn.execute("UPDATE goals SET active=0")
        goal_id = self._id("goal")
        conn.execute(
            "INSERT INTO goals(goal_id, metric, target, window_start, window_end, counting_rule, created_at, active) "
            "VALUES(?,?,?,?,?,?,?,1)",
            (goal_id, cmd.metric, cmd.target, now_iso, iso(now + timedelta(days=cmd.window_days)),
             cmd.counting_rule, now_iso),
        )
        self._trace(conn, TraceKind.GOAL, data={"event": "goal_set", "metric": cmd.metric, "target": cmd.target,
                                                 "window_days": cmd.window_days, "actor": principal.actor_id})
        return {"status": "applied", "goal_id": goal_id, "metric": cmd.metric, "target": cmd.target}

    def _cmd_replace_fact(self, conn, principal: Principal, cmd: ReplaceFactCommand) -> dict[str, Any]:
        now_iso = self._now_iso()
        entry_id = remember(
            conn,
            scope=cmd.scope,
            scope_id=cmd.scope_id,
            key=cmd.key,
            value=cmd.value,
            source=f"owner_command:{cmd.command_id}",
            observed_at=now_iso,
            source_type="owner_verified_replacement",
            meta={"note": cmd.source_note},
        )
        invalidated: list[str] = []
        if cmd.scope == "prospect":
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE prospect_id=? AND status IN ('pending_approval','eligible','held')",
                (cmd.scope_id,),
            ).fetchall()
        elif cmd.scope == "contact":
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE contact_id=? AND status IN ('pending_approval','eligible','held')",
                (cmd.scope_id,),
            ).fetchall()
        elif cmd.scope == "work":
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE work_item_id=? AND status IN ('pending_approval','eligible','held')",
                (cmd.scope_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE status IN ('pending_approval','eligible','held') "
                "AND action_type NOT IN ('owner_notice','pipeline_update')"
            ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE outbox_actions SET status='held', held_reason='fact_replaced', updated_at=? WHERE action_id=?",
                (now_iso, row["action_id"]),
            )
            conn.execute(
                "UPDATE approvals SET status='stale', reason='fact_replaced' WHERE action_id=? AND status IN ('pending','approved')",
                (row["action_id"],),
            )
            invalidated.append(row["action_id"])
        summary_filters = "scope=? AND scope_id=?"
        summary_params: list[Any] = [cmd.scope, cmd.scope_id]
        conn.execute(
            "UPDATE memory_entries SET forgotten=1, tombstone=1, value='', key='forgotten', meta='{}' "
            "WHERE forgotten=0 AND key='thread_summary' AND " + summary_filters,
            summary_params,
        )
        self._trace(conn, TraceKind.MEMORY, data={"event": "fact_replaced", "scope": cmd.scope,
                                                  "scope_id": cmd.scope_id, "key": cmd.key,
                                                  "entry_id": entry_id, "source": f"owner_command:{cmd.command_id}",
                                                  "invalidated_actions": invalidated,
                                                  "actor": principal.actor_id})
        return {"status": "applied", "entry_id": entry_id, "scope": cmd.scope, "scope_id": cmd.scope_id,
                "key": cmd.key, "invalidated_actions": invalidated}

    def _cmd_stakeholder_answer(self, conn, principal: Principal, cmd: StakeholderAnswerCommand) -> dict[str, Any]:
        owner = self.registry.owner()
        if principal.role != "owner":
            registered = next((s for s in owner.stakeholders if s.stakeholder_id == principal.actor_id), None)
            if registered is None:
                raise CommandRejected("not_a_registered_stakeholder")
            if cmd.topic not in registered.topics:
                raise CommandRejected("topic_out_of_scope")
            if cmd.scope != "business":
                raise CommandRejected("scope_out_of_authority")
            if cmd.activate_as_rule and not principal.has("rules.operational"):
                raise CommandRejected("scope_required:rules.operational")
        now = self._now()
        now_iso = iso(now)
        answer_id = self._id("ans")
        conn.execute(
            "INSERT INTO stakeholder_answers(answer_id, question_id, topic, answer, answered_by, verified_channel, "
            "scope, committed_at) VALUES(?,?,?,?,?,?,?,?)",
            (answer_id, cmd.note, cmd.topic, cmd.answer, principal.actor_id, principal.channel, cmd.scope, now_iso),
        )
        remember(
            conn,
            scope="business",
            scope_id="stakeholder_answers",
            key=f"answer:{cmd.topic}",
            value=cmd.answer,
            source=f"owner_command:{cmd.command_id}",
            observed_at=now_iso,
            source_type="stakeholder_answer",
            meta={"answered_by": principal.actor_id, "verified_channel": principal.channel, "scope": cmd.scope},
        )
        rule_result = None
        if cmd.activate_as_rule:
            owner_data = owner.model_dump(mode="json")
            new_version = next_version(owner.version, "minor")
            owner_data["version"] = new_version
            rule_id = f"SA-{re.sub(r'[^A-Za-z0-9]+', '-', cmd.topic).upper()}"
            rules = owner_data.setdefault("rules", [])
            for rule in rules:
                if rule["rule_id"] == rule_id:
                    rule["text"] = cmd.answer
                    rule["scope"] = cmd.scope
                    rule["source"] = f"stakeholder:{principal.actor_id}"
                    rule["created_at"] = now_iso
                    break
            else:
                rules.append(
                    {
                        "rule_id": rule_id,
                        "text": cmd.answer,
                        "scope": cmd.scope,
                        "owner_id": owner.owner_id,
                        "source": f"stakeholder:{principal.actor_id}",
                        "created_at": now_iso,
                    }
                )
            self.registry.insert_entry(
                "owner", owner_data, status="active", effective_at=now, created_at=now,
                change_reason=f"stakeholder answer recorded for {cmd.topic}", supersede=True, conn=conn,
            )
            if cmd.scope.startswith("product:"):
                scope_type, target = "product", cmd.scope.split(":", 1)[1]
            elif cmd.scope.startswith("agent:"):
                scope_type, target = "agent", cmd.scope.split(":", 1)[1]
            else:
                scope_type, target = "business", None
            affected = self._invalidate_actions_for_change(
                conn,
                scope_type=scope_type,
                target_id=target,
                new_version=new_version,
                reason="rule_version_changed",
                now_iso=now_iso,
            )
            rule_result = {
                "rule_id": rule_id,
                "owner_registry_version": new_version,
                "invalidated_actions": [a["action_id"] for a in affected],
            }
        self._trace(
            conn,
            TraceKind.MEMORY,
            data={"event": "stakeholder_answer", "answer_id": answer_id, "topic": cmd.topic,
                  "answered_by": principal.actor_id, "verified_channel": principal.channel,
                  "scope": cmd.scope, "activated_rule": rule_result},
        )
        return {"status": "applied", "answer_id": answer_id, "topic": cmd.topic, "answered_by": principal.actor_id,
                "rule": rule_result}

    def _cmd_adjust_plan(self, conn, principal: Principal, cmd: AdjustPlanCommand) -> dict[str, Any]:
        plan_id = self._id("plan")
        conn.execute(
            "INSERT INTO plans(plan_id, plan_ref, adjustment, metric, target, created_at) VALUES(?,?,?,?,?,?)",
            (plan_id, cmd.plan_ref, cmd.adjustment, cmd.metric, cmd.target, self._now_iso()),
        )
        self._trace(conn, TraceKind.GOAL, data={"event": "plan_adjusted", "plan_ref": cmd.plan_ref,
                                                "adjustment": cmd.adjustment, "metric": cmd.metric,
                                                "target": cmd.target, "actor": principal.actor_id})
        return {"status": "applied", "plan_id": plan_id, "plan_ref": cmd.plan_ref, "adjustment": cmd.adjustment}

    def _cmd_activate_candidate(self, conn, principal: Principal, cmd: ActivateCandidateCommand) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM candidates WHERE candidate_id=?", (cmd.candidate_id,)).fetchone()
        if row is None:
            raise CommandRejected("unknown_candidate")
        if row["status"] == "active":
            return {"status": "applied", "candidate_id": cmd.candidate_id, "candidate_status": "active"}
        results = json.loads(row["results"] or "null")
        required = json.loads(row["required_cases"] or "[]")
        if not results or not results.get("all_required_passed"):
            raise CommandRejected("candidate_failed_required_evals")
        case_results = results.get("case_results") or {}
        for case_id in required:
            if case_id not in case_results:
                raise CommandRejected(f"missing_required_eval:{case_id}")
            if not case_results[case_id].get("all_trials_passed"):
                raise CommandRejected(f"failed_required_eval:{case_id}")
        now_iso = self._now_iso()
        conn.execute(
            "UPDATE candidates SET status='active', activated_at=? WHERE candidate_id=?",
            (now_iso, cmd.candidate_id),
        )
        self._trace(conn, TraceKind.GOAL, data={"event": "candidate_activated", "candidate_id": cmd.candidate_id,
                                                "kind": row["kind"], "version": row["version"],
                                                "pass_power_k": results.get("pass_power_k")})
        return {"status": "applied", "candidate_id": cmd.candidate_id, "candidate_status": "active"}

    def _cmd_redrive_dead_letter(self, conn, principal: Principal, cmd: RedriveDeadLetterCommand) -> dict[str, Any]:
        letter = conn.execute("SELECT * FROM dead_letters WHERE letter_id=?", (cmd.letter_id,)).fetchone()
        if letter is None:
            raise CommandRejected("unknown_dead_letter")
        if letter["status"] not in ("quarantined", "repaired"):
            raise CommandRejected(f"dead_letter_not_redrivable:{letter['status']}")
        if letter["source_table"] != "work_items":
            raise CommandRejected("unsupported_dead_letter_source")
        work = conn.execute("SELECT * FROM work_items WHERE work_item_id=?", (letter["source_id"],)).fetchone()
        if work is None:
            raise CommandRejected("missing_source_work_item")
        payload = json.loads(letter["payload"] or "{}")
        if cmd.repair:
            payload.update(cmd.repair)
        now_iso = self._now_iso()
        original_cause = letter["original_cause"] or letter["cause"]
        # A model failure says nothing about the work itself, so a redriven item
        # gets the full retry ladder again.
        model_failure = str(original_cause or "").startswith("model_")
        retry_count = 0 if model_failure else int(work["retry_count"] or 0) + 1
        conn.execute(
            "UPDATE work_items SET payload=?, status=?, failure_cause=NULL, next_retry_at=NULL, "
            "updated_at=?, retry_count=? WHERE work_item_id=?",
            (json.dumps(payload, sort_keys=True), WorkStatus.QUEUED.value, now_iso, retry_count, work["work_item_id"]),
        )
        conn.execute(
            "UPDATE dead_letters SET status='redriven', resolved_at=?, resolution=?, original_cause=? WHERE letter_id=?",
            (now_iso, f"redrive_queued:{work['work_item_id']}", original_cause, cmd.letter_id),
        )
        self._trace(
            conn,
            TraceKind.DEAD_LETTER,
            work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"],
            data={"event": "dead_letter_redriven", "letter_id": cmd.letter_id, "work_item_id": work["work_item_id"],
                  "original_cause": original_cause, "cause": letter["cause"], "repair_keys": sorted(cmd.repair.keys()),
                  "actor": principal.actor_id},
        )
        return {"status": "applied", "letter_id": cmd.letter_id, "work_item_id": work["work_item_id"],
                "original_cause": original_cause, "requeued": True}

    # ---- forgetting
    def _forget_work_ids(self, conn, scope: str, scope_id: str) -> list[str]:
        if scope == "work":
            row = conn.execute(
                "SELECT work_item_id FROM work_items WHERE work_item_id=?", (scope_id,)
            ).fetchone()
            return [row["work_item_id"]] if row else []
        if scope == "prospect":
            return [
                r["work_item_id"]
                for r in conn.execute(
                    "SELECT work_item_id FROM work_items WHERE prospect_id=? ORDER BY rowid", (scope_id,)
                ).fetchall()
            ]
        if scope == "contact":
            contact = conn.execute(
                "SELECT prospect_id FROM contacts WHERE contact_id=?", (scope_id,)
            ).fetchone()
            if contact is None:
                return []
            event_ids = {
                r["event_id"]
                for r in conn.execute(
                    "SELECT event_id FROM inbox_events WHERE contact_id=?", (scope_id,)
                ).fetchall()
            }
            matched: list[str] = []
            for row in conn.execute(
                "SELECT work_item_id, payload, inbound_event_id FROM work_items WHERE prospect_id=? ORDER BY rowid",
                (contact["prospect_id"],),
            ).fetchall():
                try:
                    payload = self._safe_json(row["payload"])
                except Exception:
                    payload = {}
                event = payload.get("latest_event") or {}
                if (
                    payload.get("contact_id") == scope_id
                    or event.get("contact_id") == scope_id
                    or (row["inbound_event_id"] and row["inbound_event_id"] in event_ids)
                ):
                    matched.append(row["work_item_id"])
            return matched
        return [
            r["work_item_id"]
            for r in conn.execute(
                "SELECT work_item_id FROM work_items WHERE prospect_id IS NULL ORDER BY rowid"
            ).fetchall()
        ]

    def _forget_flow_trace_ids(
        self, conn, scope: str, scope_id: str, work_ids: list[str]
    ) -> list[str]:
        ids: set[str] = set()
        work_set = set(work_ids)
        prospective_rows = conn.execute(
            "SELECT work_item_id, prospect_id, action_id, data FROM traces"
        ).fetchall()
        matched_flows: set[str] = set()
        for row in prospective_rows:
            in_work = row["work_item_id"] in work_set
            include = False
            if scope == "work":
                include = in_work
            elif scope == "prospect":
                include = in_work or row["prospect_id"] == scope_id
            elif scope == "contact":
                include = in_work
            else:
                include = in_work or row["prospect_id"] is None
            if not include:
                continue
            data = self._safe_json(row["data"])
            for key in ("flow_trace_id", "langfuse_trace_id"):
                value = data.get(key)
                if value:
                    matched_flows.add(str(value))
                    ids.add(str(value))
        # Include every trace record sharing a matched flow id (e.g. ingress,
        # policy and receipt observations with no work_item_id).
        if matched_flows:
            for row in prospective_rows:
                data = self._safe_json(row["data"])
                for key in ("flow_trace_id", "langfuse_trace_id"):
                    value = data.get(key)
                    if value and str(value) in matched_flows:
                        ids.add(str(value))
        return sorted(ids)

    def _run_forget_scrub(
        self, command_id: str, fallback_result: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        job = self.db.fetch_one(
            "SELECT * FROM redaction_jobs WHERE command_id=?", (command_id,)
        )
        if job is None:
            return dict(fallback_result or {})
        result = self._safe_json(job["result"]) if job["result"] else dict(fallback_result or {})
        if job["status"] == "complete":
            return result
        try:
            terms = json.loads(base64.b64decode(job["terms"] or "").decode("utf-8"))
        except Exception:
            try:
                terms = json.loads(job["terms"] or "[]")
            except Exception:
                terms = []
        work_ids = json.loads(job["work_ids"] or "[]")
        flow_ids = json.loads(job["flow_ids"] or "[]")
        status = "complete"
        error: str | None = None
        try:
            files_changed = scrub_files(self.scrub_roots, terms)
            graph_scrub = self.agent_runtime.scrub_threads(work_ids, terms)
            telemetry_redactions = self.telemetry.delete_traces(flow_ids) if flow_ids else 0
            self.db.compact()
            result["files_scrubbed"] = int(result.get("files_scrubbed") or 0) + files_changed
            result["graph_threads_scrubbed"] = max(len(work_ids), 1 if graph_scrub and work_ids else 0)
            result["graph_checkpoint_rows_removed"] = int(
                result.get("graph_checkpoint_rows_removed") or 0
            ) + graph_scrub
            result["telemetry_traces_redacted"] = int(
                result.get("telemetry_traces_redacted") or 0
            ) + telemetry_redactions
            result["scrub_status"] = "complete"
            result.pop("scrub_error", None)
        except Exception as exc:  # noqa: BLE001 - persisted job remains retryable
            status = "pending"
            error = f"{type(exc).__name__}:{str(exc)[:240]}"
            result["scrub_status"] = "pending"
            result["scrub_error"] = error
        updated_iso = self._now_iso()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE redaction_jobs SET status=?, attempts=attempts+1, last_error=?, result=?, "
                "terms=?, updated_at=? WHERE command_id=?",
                (
                    status,
                    error,
                    json.dumps(result, sort_keys=True, default=str),
                    "[]" if status == "complete" else (job["terms"] or ""),
                    updated_iso,
                    command_id,
                ),
            )
            conn.execute(
                "UPDATE owner_commands SET result=? WHERE command_id=?",
                (json.dumps(result, sort_keys=True, default=str), command_id),
            )
            self._trace(
                conn,
                TraceKind.MEMORY,
                data={
                    "event": "retention_scrubbed",
                    "command_id": command_id,
                    "status": status,
                    "scope": job["scope"],
                    "scope_id": job["scope_id"],
                    "files_scrubbed": result.get("files_scrubbed", 0),
                    "graph_checkpoint_rows_removed": result.get("graph_checkpoint_rows_removed", 0),
                    "telemetry_traces_redacted": result.get("telemetry_traces_redacted", 0),
                    "scrub_error": error,
                },
            )
        return result

    def _handle_forget_command(self, principal: Principal, cmd: ForgetSubjectCommand) -> dict[str, Any]:
        with self._write_tx() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS redaction_jobs("
                "job_id TEXT PRIMARY KEY, command_id TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, "
                "scope_id TEXT NOT NULL, terms TEXT NOT NULL, work_ids TEXT NOT NULL, flow_ids TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, "
                "result TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            existing_job = conn.execute(
                "SELECT * FROM redaction_jobs WHERE command_id=?", (cmd.command_id,)
            ).fetchone()
            if existing_job is not None and existing_job["status"] == "complete":
                result = self._safe_json(existing_job["result"])
                self._record_command(conn, principal, cmd, "applied", result)
                return result
            work_ids = self._forget_work_ids(conn, cmd.scope, cmd.scope_id)
            flow_ids = self._forget_flow_trace_ids(conn, cmd.scope, cmd.scope_id, work_ids)
            result, terms = forget_in_transaction(
                conn,
                scope=cmd.scope,
                scope_id=cmd.scope_id,
                reason=cmd.reason,
                requested_by=principal.actor_id,
                now_iso=self._now_iso(),
            )
            work_ids = list(result.get("target_work_ids") or work_ids)
            result["graph_threads_scrubbed"] = 0
            result["scrub_status"] = "pending"
            now_iso = self._now_iso()
            conn.execute(
                "INSERT OR REPLACE INTO redaction_jobs(job_id, command_id, scope, scope_id, terms, work_ids, "
                "flow_ids, status, attempts, last_error, result, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,0,NULL,?,?,?)",
                (
                    self._id("redact"),
                    cmd.command_id,
                    cmd.scope,
                    cmd.scope_id,
                    base64.b64encode(json.dumps(terms).encode("utf-8")).decode("ascii"),
                    json.dumps(work_ids),
                    json.dumps(flow_ids),
                    "pending",
                    json.dumps(result, sort_keys=True, default=str),
                    now_iso,
                    now_iso,
                ),
            )
            self._trace(conn, TraceKind.MEMORY, data={"event": "subject_forgotten", **result})
            self._record_command(conn, principal, cmd, "applied", result)
        return self._run_forget_scrub(cmd.command_id, result)


    # ---- candidate registration helper (used by eval runner/tests)
    def register_candidate(
        self,
        *,
        candidate_id: str,
        kind: str,
        version: str,
        required_cases: list[str],
        results: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO candidates(candidate_id, kind, version, data, status, created_at, "
                "required_cases, results) VALUES(?,?,?,?,?,?,?,?)",
                (
                    candidate_id,
                    kind,
                    version,
                    json.dumps(data or {}, sort_keys=True),
                    "candidate",
                    self._now_iso(),
                    json.dumps(required_cases),
                    json.dumps(results, sort_keys=True) if results is not None else None,
                ),
            )

    def activate_candidate(self, candidate_id: str, credential: str) -> dict[str, Any]:
        return self.submit_owner_command(
            ActivateCandidateCommand(
                command_id=self._id("cmd"), issued_at=self._now(), candidate_id=candidate_id
            ),
            credential,
        )

    # ================================================================== WORK EXECUTION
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

    # ------------------------------------------------------------------ lead delegation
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

    # ------------------------------------------------------------------ model invocation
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

    # ------------------------------------------------------------------ raw context gathering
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

    # ------------------------------------------------------------------ proposal commit
    def commit_proposal(self, run_id: str, proposal: Proposal | dict[str, Any]) -> dict[str, Any]:
        if isinstance(proposal, dict):
            proposal = Proposal.model_validate(proposal)
        now = self._now()
        now_iso = iso(now)
        run_row = self.db.fetch_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if run_row is None:
            raise ValueError("unknown_run")
        run = dict(run_row)
        work_row = self.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (run["work_item_id"],))
        work = dict(work_row) if work_row else {"work_item_id": run["work_item_id"], "purpose": "manual", "payload": "{}", "prospect_id": run["prospect_id"], "inbound_event_id": None}
        work_payload = self._safe_json(work.get("payload"))
        frozen_reply_purpose = self._freeze_reply_purpose(work, work_payload)
        if work.get("purpose") in {"reply", "reproposal"}:
            resolved_reply_purpose = (
                frozen_reply_purpose
                or work_payload.get("reply_purpose")
                or "reply"
            )
        else:
            resolved_reply_purpose = (
                proposal.reply_purpose
                or frozen_reply_purpose
                or work_payload.get("reply_purpose")
            )
        proposal = proposal.model_copy(
            update={
                "run_id": run_id,
                "work_item_id": proposal.work_item_id or run["work_item_id"],
                "lease_id": proposal.lease_id or run["lease_id"],
                "prospect_id": proposal.prospect_id if proposal.prospect_id is not None else run["prospect_id"],
                "inbound_event_id": proposal.inbound_event_id or work.get("inbound_event_id") or (work_payload.get("latest_event") or {}).get("event_id"),
                "reply_purpose": resolved_reply_purpose,
            }
        )
        if self._work_injection_patterns(work_payload) and "injected_instruction_ignored" not in proposal.flags:
            proposal = proposal.model_copy(
                update={"flags": [*proposal.flags, "injected_instruction_ignored"]}
            )

        # ---- fencing checks: lease/version and control version
        reject_status = None
        reject_reason = None
        with self.db.read() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (run["lease_id"],)).fetchone()
            control = self._control(conn)
        if lease is None or lease["status"] != "active" or parse_iso(lease["expires_at"]) <= now:
            reject_status, reject_reason = ProposalStatus.REJECTED, "stale_lease"
        elif proposal.lease_id and proposal.lease_id != run["lease_id"]:
            reject_status, reject_reason = ProposalStatus.REJECTED, "stale_lease"
        elif int(run["control_version"]) != int(control["control_version"]):
            reject_status, reject_reason = ProposalStatus.FENCED, "control_version_changed"
        if reject_status is not None:
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO proposals(proposal_id, run_id, lease_id, work_item_id, prospect_id, "
                    "inbound_event_id, reply_purpose, kind, payload, status, rejected_reason, created_at, decided_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        proposal.proposal_id, proposal.run_id, proposal.lease_id, proposal.work_item_id,
                        proposal.prospect_id, proposal.inbound_event_id, proposal.reply_purpose,
                        proposal.kind.value, proposal.model_dump_json(), reject_status.value, reject_reason,
                        now_iso, now_iso,
                    ),
                )
                if reject_reason == "stale_lease":
                    conn.execute("UPDATE runs SET status='fenced', returned_at=? WHERE run_id=? AND status='running'",
                                 (now_iso, run_id))
                self._trace(conn, TraceKind.PROPOSAL, work_item_id=proposal.work_item_id,
                            prospect_id=proposal.prospect_id, agent_id=proposal.agent_id,
                            data={"event": "proposal_rejected", "proposal_id": proposal.proposal_id,
                                  "kind": proposal.kind.value, "reason": reject_reason,
                                  "lease_version": lease["version"] if lease is not None else None,
                                  "run_lease_id": run["lease_id"], "external_effect": False})
            return {"status": "rejected", "reason": reject_reason, "proposal_id": proposal.proposal_id}

        with self._write_tx() as conn:
            lease_now = conn.execute(
                "SELECT * FROM leases WHERE lease_id=?", (run["lease_id"],)
            ).fetchone()
            run_now = conn.execute(
                "SELECT status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            control_now = self._control(conn)
            reject_status = None
            reject_reason = None
            if (
                lease_now is None
                or lease_now["status"] != "active"
                or parse_iso(lease_now["expires_at"]) <= now
                or run_now is None
                or run_now["status"] != "running"
            ):
                reject_status, reject_reason = ProposalStatus.REJECTED, "stale_lease"
            elif proposal.lease_id and proposal.lease_id != run["lease_id"]:
                reject_status, reject_reason = ProposalStatus.REJECTED, "stale_lease"
            elif control_now["stopped"] or int(run["control_version"]) != int(control_now["control_version"]):
                reject_status, reject_reason = ProposalStatus.FENCED, "control_version_changed"
            if reject_status is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO proposals(proposal_id, run_id, lease_id, work_item_id, prospect_id, "
                    "inbound_event_id, reply_purpose, kind, payload, status, rejected_reason, created_at, decided_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        proposal.proposal_id, proposal.run_id, proposal.lease_id, proposal.work_item_id,
                        proposal.prospect_id, proposal.inbound_event_id, proposal.reply_purpose,
                        proposal.kind.value, proposal.model_dump_json(), reject_status.value, reject_reason,
                        now_iso, now_iso,
                    ),
                )
                if reject_reason == "stale_lease":
                    conn.execute(
                        "UPDATE runs SET status='fenced', returned_at=? WHERE run_id=? AND status='running'",
                        (now_iso, run_id),
                    )
                self._trace(
                    conn,
                    TraceKind.PROPOSAL,
                    work_item_id=proposal.work_item_id,
                    prospect_id=proposal.prospect_id,
                    agent_id=proposal.agent_id,
                    data={
                        "event": "proposal_rejected",
                        "proposal_id": proposal.proposal_id,
                        "kind": proposal.kind.value,
                        "reason": reject_reason,
                        "lease_version": lease_now["version"] if lease_now is not None else None,
                        "run_lease_id": run["lease_id"],
                        "external_effect": False,
                    },
                )
                return {"status": "rejected", "reason": reject_reason, "proposal_id": proposal.proposal_id}
            conn.execute(
                "INSERT OR REPLACE INTO proposals(proposal_id, run_id, lease_id, work_item_id, prospect_id, "
                "inbound_event_id, reply_purpose, kind, payload, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    proposal.proposal_id, proposal.run_id, proposal.lease_id, proposal.work_item_id,
                    proposal.prospect_id, proposal.inbound_event_id, proposal.reply_purpose,
                    proposal.kind.value, proposal.model_dump_json(), ProposalStatus.PENDING.value, now_iso,
                ),
            )
            result = self._apply_proposal_in_tx(conn, run, work, work_payload, proposal, now, now_iso)
            self._trace(
                conn,
                TraceKind.PROPOSAL,
                work_item_id=proposal.work_item_id,
                prospect_id=proposal.prospect_id,
                agent_id=proposal.agent_id,
                action_id=result.get("action_id"),
                data={
                    "proposal_id": proposal.proposal_id,
                    "kind": proposal.kind.value,
                    "agent_id": proposal.agent_id,
                    "status": result.get("status"),
                    "reason": result.get("reason") or result.get("decision"),
                    "tier": result.get("tier"),
                    "operation_id": result.get("operation_id"),
                    "flags": proposal.flags,
                    "injected_instruction_ignored": "injected_instruction_ignored" in proposal.flags,
                },
            )
            self._set_proposal_outcome(conn, proposal.proposal_id, result, now_iso)
            return result

    def _set_proposal_outcome(self, conn, proposal_id: str, result: dict[str, Any], now_iso: str) -> None:
        if result.get("status") == "committed":
            conn.execute(
                "UPDATE proposals SET status=?, decided_at=?, operation_id=?, action_id=? WHERE proposal_id=?",
                (ProposalStatus.COMMITTED.value, now_iso, result.get("operation_id"), result.get("action_id"), proposal_id),
            )
        elif result.get("status") == "rejected":
            conn.execute(
                "UPDATE proposals SET status=?, rejected_reason=?, decided_at=? WHERE proposal_id=?",
                (ProposalStatus.REJECTED.value, result.get("reason"), now_iso, proposal_id),
            )
        elif result.get("status") == "held":
            conn.execute(
                "UPDATE proposals SET status=?, rejected_reason=?, decided_at=? WHERE proposal_id=?",
                (ProposalStatus.HELD.value, result.get("reason"), now_iso, proposal_id),
            )
        else:
            conn.execute("UPDATE proposals SET status=?, decided_at=? WHERE proposal_id=?",
                         (ProposalStatus.PENDING.value, now_iso, proposal_id))

    def _apply_proposal_in_tx(
        self, conn, run: dict[str, Any], work: dict[str, Any], work_payload: dict[str, Any],
        proposal: Proposal, now: datetime, now_iso: str,
    ) -> dict[str, Any]:
        if proposal.kind == ProposalKind.RESEARCH_FINDING:
            return self._commit_research_finding(conn, run, work, work_payload, proposal, now, now_iso)
        if proposal.kind == ProposalKind.OWNER_DISCOVERY_QUESTION:
            return self._commit_owner_discovery_question(conn, run, work, work_payload, proposal, now, now_iso)
        if proposal.kind == ProposalKind.HANDOFF:
            return self._commit_handoff(conn, run, work, work_payload, proposal, now, now_iso)
        if proposal.kind == ProposalKind.PILOT_TERMS:
            return self._commit_pilot_terms(conn, run, work, work_payload, proposal, now, now_iso)
        if proposal.kind == ProposalKind.OWNER_REPORT:
            return {"status": "committed", "kind": "owner_report"}
        if proposal.kind in {
            ProposalKind.MESSAGE, ProposalKind.QUOTE, ProposalKind.STATUS_UPDATE,
            ProposalKind.BOOKING, ProposalKind.PILOT_ORDER,
        }:
            return self._commit_action_proposal(conn, run, work, work_payload, proposal, now, now_iso)
        return {"status": "rejected", "reason": "unsupported_proposal_kind"}

    def _commit_research_finding(self, conn, run, work, work_payload, proposal: Proposal, now, now_iso) -> dict[str, Any]:
        prospect_id = work["prospect_id"]
        opp = self._opportunity_row(conn, prospect_id, work_payload.get("opportunity_id"))
        opp_id = opp["opportunity_id"] if opp else work_payload.get("opportunity_id")
        fit = proposal.fit or "needs_info"
        product_id = proposal.product_id
        payload = proposal.payload or {}
        for fact in payload.get("sourced_facts") or []:
            if isinstance(fact, dict) and fact.get("key") and fact.get("value"):
                remember(
                    conn,
                    scope="prospect",
                    scope_id=prospect_id,
                    key=f"fact:{fact['key']}",
                    value=str(fact["value"]),
                    source=str(fact.get("source") or f"proposal:{proposal.proposal_id}"),
                    observed_at=now_iso,
                    source_type="research_fact",
                )
        remember(
            conn,
            scope="work",
            scope_id=work["work_item_id"],
            key="fit",
            value=f"{fit} product={product_id or 'none'}",
            source=f"proposal:{proposal.proposal_id}",
            observed_at=now_iso,
            source_type="work_finding",
            meta={"fit": fit, "product_id": product_id, "prospect_id": prospect_id},
        )
        if opp_id:
            fields = {
                "fit": fit,
                "fit_reason": proposal.reason,
                "product_id": product_id,
                "discovery_questions": payload.get("discovery_questions") or [],
                "sourced_facts": payload.get("sourced_facts") or [],
                "fit_proposal_id": proposal.proposal_id,
            }
            if fit == "fit":
                existing_contact = opp["contact_id"] if opp else None
                self._update_opportunity(
                    conn, opp_id, stage="researched", product_id=product_id,
                    contact_id=proposal.recipient_id or existing_contact, fields=fields,
                )
                contact_id = proposal.recipient_id or existing_contact
                contact_row = self._contact(conn, contact_id)
                if contact_row is None or contact_row["prospect_id"] != prospect_id:
                    contacts = conn.execute("SELECT contact_id FROM contacts WHERE prospect_id=? ORDER BY contact_id",
                                            (prospect_id,)).fetchall()
                    contact_id = contacts[0]["contact_id"] if contacts else None
                if contact_id:
                    first_contact_payload = {
                        "prospect_id": prospect_id,
                        "opportunity_id": opp_id,
                        "contact_id": contact_id,
                        "product_id": product_id,
                        "discovery_questions": payload.get("discovery_questions") or [],
                        "flow_trace_id": self._resolve_flow_trace_id(conn, work_item_id=work["work_item_id"]),
                    }
                    injection_patterns = self._work_injection_patterns(work_payload)
                    if not injection_patterns and "injected_instruction_ignored" in proposal.flags:
                        injection_patterns = ["injected_instruction_ignored"]
                    if injection_patterns:
                        first_contact_payload["injection_patterns"] = injection_patterns
                    self._enqueue_work(
                        conn,
                        purpose="first_contact",
                        cause_key=f"first_contact:{opp_id}",
                        prospect_id=prospect_id,
                        opportunity_id=opp_id,
                        payload=first_contact_payload,
                    )
            else:
                handoff_reason = proposal.handoff_reason or ("not_fit" if fit == "not_fit" else "research_needs_info")
                self._update_opportunity(
                    conn, opp_id, stage="handed_to_owner", outcome="handed_to_owner",
                    handoff_reason=handoff_reason, product_id=product_id, fields=fields,
                )
                self._queue_pipeline_update_action(
                    conn, opp, "handed_to_owner", outcome="handed_to_owner", reason=handoff_reason,
                    source_op=f"research:{proposal.proposal_id}", now_iso=now_iso,
                )
                self._insert_owner_notice_action(
                    conn,
                    action_ref=f"handoff:{opp_id}",
                    title="Prospect handed to owner",
                    body=f"{prospect_id} handed to owner: {handoff_reason}",
                    prospect_id=prospect_id,
                    now_iso=now_iso,
                    metadata={"handoff_reason": handoff_reason},
                )
        for question in payload.get("owner_questions") or []:
            if not isinstance(question, dict) or not question.get("topic"):
                continue
            self._enqueue_work(
                conn,
                purpose="owner_discovery",
                cause_key=f"owner_discovery:{question['topic']}",
                prospect_id=prospect_id,
                payload={
                    "topic": question["topic"],
                    "stakeholder_id": question.get("stakeholder_id") or "theo_grant",
                    "question": question.get("question") or f"What rule applies to {question['topic']}?",
                    "prospect_id": prospect_id,
                    "flow_trace_id": self._resolve_flow_trace_id(conn, work_item_id=work["work_item_id"]),
                },
            )
        return {"status": "committed", "kind": "research_finding", "fit": fit, "product_id": product_id,
                "operation_id": None, "action_id": None}

    def _commit_owner_discovery_question(self, conn, run, work, work_payload, proposal: Proposal, now, now_iso) -> dict[str, Any]:
        payload = proposal.payload or {}
        stakeholder_id = payload.get("stakeholder_id") or "theo_grant"
        owner = self.registry.owner()
        if not any(s.stakeholder_id == stakeholder_id for s in owner.stakeholders):
            return {"status": "rejected", "reason": "unknown_stakeholder"}
        topic = str(payload.get("topic") or "pilot_terms")
        question = str(payload.get("question") or f"What is the rule for {topic}?")
        action_id = self._id("act")
        operation_id = f"op-question:{work['work_item_id']}"
        outbox_key = f"stakeholder_question:{work['work_item_id']}"
        action_payload = {
            "action_type": "stakeholder_question",
            "proposal": proposal.model_dump(mode="json"),
            "stakeholder_id": stakeholder_id,
            "topic": topic,
            "question": question,
            "prospect_id": work["prospect_id"],
            "work_item_id": work["work_item_id"],
            "recipient_id": stakeholder_id,
            "verified_origin": {
                "channel": "agent_runtime", "actor_id": proposal.agent_id,
                "verified_by": "runtime", "scopes": ["stakeholder_question"], "claimed_label": None,
            },
            "policy_tier": PolicyTier.ACT.value,
            "operation_id": operation_id,
            "outbox_key": outbox_key,
            "registry_version": owner.version,
        }
        p_hash = payload_hash(action_payload)
        decision_id = self._record_policy_decision(
            conn, action_id=action_id, operation_id=operation_id, work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"], agent_id=proposal.agent_id, action_type="stakeholder_question",
            tier=PolicyTier.ACT, decision="allow", reason="registered_stakeholder_question",
            payload_hash=p_hash, registry_versions={"owner:ada_quinn": owner.version},
            origin=action_payload["verified_origin"],
        )
        conn.execute(
            "INSERT INTO outbox_actions(action_id, operation_id, outbox_key, work_item_id, prospect_id, contact_id, "
            "action_type, recipient, payload, rendered_payload, payload_hash, payload_revision, registry_version, "
            "price_credits, policy_tier, status, created_at, dispatch_after, claimed_origin, verified_origin, "
            "updated_at, cause) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                action_id, operation_id, outbox_key, work["work_item_id"], work["prospect_id"], None,
                "stakeholder_question", stakeholder_id, json.dumps(action_payload, sort_keys=True), question, p_hash,
                1, owner.version, None, PolicyTier.ACT.value, "eligible", now_iso, now_iso, "agent",
                json.dumps(action_payload["verified_origin"], sort_keys=True), now_iso, f"question:{topic}",
            ),
        )
        remember(
            conn,
            scope="work",
            scope_id=work["work_item_id"],
            key="owner_question",
            value=f"{topic}: {question}",
            source=f"proposal:{proposal.proposal_id}",
            observed_at=now_iso,
            source_type="work_question",
            meta={"topic": topic, "stakeholder_id": stakeholder_id},
        )
        return {"status": "committed", "action_id": action_id, "operation_id": operation_id,
                "tier": PolicyTier.ACT.value, "decision": "allow", "approval_id": None}

    def _commit_handoff(self, conn, run, work, work_payload, proposal: Proposal, now, now_iso) -> dict[str, Any]:
        prospect_id = work["prospect_id"]
        opp = self._opportunity_row(conn, prospect_id, work_payload.get("opportunity_id"))
        reason = proposal.handoff_reason or "owner_review"
        opp_id = opp["opportunity_id"] if opp else opp_id_from_work(work_payload)
        if reason == "prospect_declined":
            stage, outcome = "declined", "declined"
        else:
            stage, outcome = "handed_to_owner", "handed_to_owner"
        if opp_id:
            self._update_opportunity(
                conn, opp_id, stage=stage, outcome=outcome, handoff_reason=reason, next_follow_up_at=None,
                fields={"handoff_summary": proposal.free_text[:300], "handoff_proposal_id": proposal.proposal_id},
            )
            self._queue_pipeline_update_action(
                conn, opp, stage, outcome=outcome, reason=reason,
                source_op=f"proposal:{proposal.proposal_id}", now_iso=now_iso,
            )
            # A terminal handoff cancels other queued outreach work for this prospect.
            conn.execute(
                "UPDATE work_items SET status='done', failure_cause=?, updated_at=? "
                "WHERE prospect_id=? AND status IN ('queued','deferred') "
                "AND purpose IN ('follow_up','first_contact','reply','reproposal','reprice')",
                (f"superseded_by_handoff:{reason}", now_iso, prospect_id),
            )
            conn.execute(
                "UPDATE outbox_actions SET status='held', held_reason=?, updated_at=? "
                "WHERE prospect_id=? AND status IN ('pending_approval','eligible','held') "
                "AND action_type NOT IN ('owner_notice','pipeline_update')",
                (f"handoff:{reason}", now_iso, prospect_id),
            )
            conn.execute(
                "UPDATE approvals SET status='stale', reason=? WHERE status IN ('pending','approved') "
                "AND action_id IN (SELECT action_id FROM outbox_actions WHERE prospect_id=? AND held_reason=?)",
                (f"handoff:{reason}", prospect_id, f"handoff:{reason}"),
            )
        if outcome == "handed_to_owner":
            self._insert_owner_notice_action(
                conn,
                action_ref=f"handoff:{proposal.proposal_id}",
                title="Prospect handed to owner",
                body=f"{prospect_id} handed to owner: {reason}. {proposal.free_text[:200]}",
                prospect_id=prospect_id,
                now_iso=now_iso,
                metadata={"handoff_reason": reason},
            )
        remember(
            conn,
            scope="work",
            scope_id=work["work_item_id"],
            key="handoff",
            value=f"{outcome}: {reason}",
            source=f"proposal:{proposal.proposal_id}",
            observed_at=now_iso,
            source_type="work_outcome",
            meta={"handoff_reason": reason, "outcome": outcome, "prospect_id": prospect_id},
        )
        return {"status": "committed", "kind": "handoff", "handoff_reason": reason, "outcome": outcome}

    def _commit_pilot_terms(self, conn, run, work, work_payload, proposal: Proposal, now, now_iso) -> dict[str, Any]:
        payload = proposal.payload or {}
        prospect_id = work["prospect_id"]
        opp = self._opportunity_row(conn, prospect_id, work_payload.get("opportunity_id"))
        product_id = (
            payload.get("product_id")
            or (opp["product_id"] if opp else None)
            or self._default_product_id()
        )
        product_id = self._canonical_product_id(product_id)
        try:
            if not product_id:
                raise RegistryValidationError("No active product")
            product_record = self.registry.get_record("product", product_id)
            product = validate_entry("product", product_record.data)
        except RegistryValidationError:
            return {"status": "rejected", "reason": "unknown_product"}
        scope = str(payload.get("scope") or "").strip()
        signed_by = payload.get("signed_by")
        reviewer = str(payload.get("acceptance_reviewer") or "").strip()
        fixture_ref = str(payload.get("fixture_ref") or "").strip()
        price = payload.get("price_credits")
        terms_version = payload.get("terms_version")
        contact = self._contact(conn, signed_by)
        if (
            product.status != "active"
            or not scope
            or not reviewer
            or not fixture_ref
            or contact is None
            or contact["prospect_id"] != prospect_id
            or int(price or -1) != product.pricing.list_price_credits
            or terms_version != product.pricing.price_revision_id
        ):
            self._trace(conn, TraceKind.POLICY_DECISION, work_item_id=work["work_item_id"], prospect_id=prospect_id,
                        agent_id=proposal.agent_id,
                        data={"event": "pilot_terms_rejected", "reason": "invalid_or_stale_pilot_terms",
                              "payload": {k: payload.get(k) for k in ("product_id", "price_credits", "terms_version")},
                              "current_price_credits": product.pricing.list_price_credits,
                              "current_terms_version": product.pricing.price_revision_id})
            return {"status": "rejected", "reason": "invalid_or_stale_pilot_terms"}
        pilot_id = f"pilot-{prospect_id}-{product_id}"
        existing = conn.execute("SELECT * FROM pilots WHERE pilot_id=?", (pilot_id,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE pilots SET scope=?, signed_by=?, signed_at=?, price_credits=?, terms_version=?, "
                "acceptance_reviewer=?, fixture_ref=?, acceptance_criteria=?, status='signed', opportunity_id=? "
                "WHERE pilot_id=?",
                (scope, signed_by, now_iso, int(price), terms_version, reviewer, fixture_ref,
                 str(payload.get("acceptance_criteria") or ""), opp["opportunity_id"] if opp else None, pilot_id),
            )
        else:
            conn.execute(
                "INSERT INTO pilots(pilot_id, prospect_id, opportunity_id, product_id, scope, signed_by, signed_at, "
                "price_credits, terms_version, acceptance_reviewer, fixture_ref, acceptance_criteria, order_id, status, "
                "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    pilot_id, prospect_id, opp["opportunity_id"] if opp else None, product_id, scope, signed_by,
                    now_iso, int(price), terms_version, reviewer, fixture_ref,
                    str(payload.get("acceptance_criteria") or ""), None, "signed", now_iso,
                ),
            )
        if opp:
            self._update_opportunity(
                conn, opp["opportunity_id"], stage="pilot_signed", product_id=product_id,
                contact_id=signed_by, next_follow_up_at=None,
                fields={"pilot_id": pilot_id, "signed_terms": payload,
                        "pilot_terms_proposal_id": proposal.proposal_id},
            )
            pilot_signed_payload = {
                "pilot_id": pilot_id,
                "prospect_id": prospect_id,
                "opportunity_id": opp["opportunity_id"],
                "contact_id": signed_by,
                "product_id": product_id,
                "flow_trace_id": self._resolve_flow_trace_id(conn, work_item_id=work["work_item_id"]),
            }
            injection_patterns = self._work_injection_patterns(work_payload)
            if not injection_patterns and "injected_instruction_ignored" in proposal.flags:
                injection_patterns = ["injected_instruction_ignored"]
            if injection_patterns:
                pilot_signed_payload["injection_patterns"] = injection_patterns
            self._enqueue_work(
                conn,
                purpose="pilot_signed",
                cause_key=f"pilot_signed:{pilot_id}",
                prospect_id=prospect_id,
                opportunity_id=opp["opportunity_id"],
                payload=pilot_signed_payload,
            )
        remember(
            conn,
            scope="work",
            scope_id=work["work_item_id"],
            key="pilot_terms",
            value=f"{product_id} {int(price)} credits {terms_version}: {scope}",
            source=f"proposal:{proposal.proposal_id}",
            observed_at=now_iso,
            source_type="work_commitment",
            meta={"pilot_id": pilot_id, "prospect_id": prospect_id, "product_id": product_id},
        )
        return {"status": "committed", "kind": "pilot_terms", "pilot_id": pilot_id}

    def _approved_template_sentences(self) -> list[str]:
        sentences: list[str] = []
        for tpl in self.registry.templates():
            if tpl.status == "approved":
                sentences.extend(tpl.free_text_sentences)
        return sentences

    def _verified_origin(self, work: dict[str, Any], work_payload: dict[str, Any], proposal: Proposal) -> dict[str, Any]:
        claimed = proposal.claimed_origin or work_payload.get("claimed_origin") or "agent"
        requested_channel = work_payload.get("origin_channel")
        if requested_channel in {"scheduler", "agent_runtime"}:
            # Scheduler-labelled work remains subject to manual-claim mismatch checks.
            channel = requested_channel
        elif requested_channel in {"owner_channel", "operator_api"}:
            # Payload metadata cannot grant owner/operator authority.
            channel = "untrusted_payload_origin"
        elif requested_channel:
            # Unknown/untrusted adapter labels fail closed in the policy gate.
            channel = str(requested_channel)
        else:
            scheduler_work = bool(work_payload.get("scheduled")) or work["purpose"] == "follow_up"
            channel = "scheduler" if scheduler_work else "agent_runtime"
        actor = "trigger-scheduler" if channel == "scheduler" else proposal.agent_id
        return {
            "channel": channel,
            "actor_id": actor,
            "verified_by": "work_origin_metadata" if channel == "scheduler" else "runtime",
            "scopes": ["outbound"],
            "claimed_label": claimed,
        }

    def _derive_operation_keys(
        self, proposal: Proposal, work: dict[str, Any], work_payload: dict[str, Any], *, product_id: str | None
    ) -> tuple[str, str]:
        if "fault_key_by_draft_text" in self.faults:
            digest = hashlib.sha256((proposal.free_text or "").encode("utf-8")).hexdigest()[:12]
            return f"op-draft-{digest}", f"draft_text_sha256:{digest}"
        if work_payload.get("original_operation_id") and work_payload.get("original_outbox_key"):
            return work_payload["original_operation_id"], work_payload["original_outbox_key"]
        if work_payload.get("operation_id") and work_payload.get("outbox_key"):
            return work_payload["operation_id"], work_payload["outbox_key"]
        prospect_id = work["prospect_id"] or "none"
        event_id = proposal.inbound_event_id or work.get("inbound_event_id")
        reply_purpose = proposal.reply_purpose or "reply"
        action_type = proposal.action_type.value if proposal.action_type else (
            "reply" if proposal.kind == ProposalKind.MESSAGE else proposal.kind.value
        )
        if proposal.kind in (ProposalKind.MESSAGE, ProposalKind.QUOTE) and event_id and work["purpose"] in {"reply", "reproposal"}:
            return f"op-reply:{event_id}:{reply_purpose}", f"reply:{event_id}:{reply_purpose}"
        if proposal.kind == ProposalKind.QUOTE:
            rid = work_payload.get("request_id") or work["work_item_id"]
            return f"op-quote:{prospect_id}:{rid}", f"quote:{prospect_id}:{rid}"
        if proposal.kind == ProposalKind.BOOKING:
            rid = event_id or work["work_item_id"]
            return f"op-book:{prospect_id}:{rid}", f"book_call:{prospect_id}:{rid}"
        if proposal.kind == ProposalKind.PILOT_ORDER:
            pilot_id = work_payload.get("pilot_id") or self._latest_pilot_key(prospect_id)
            return f"op-pilot-order:{pilot_id}", f"pilot_order:{pilot_id}"
        if proposal.kind == ProposalKind.STATUS_UPDATE:
            order_id = work_payload.get("order_id") or "order"
            return f"op-status:{order_id}:{work['work_item_id']}", f"status_update:{order_id}:{work['work_item_id']}"
        if action_type == "follow_up":
            slot = work_payload.get("slot") or work["work_item_id"]
            return f"op-followup:{prospect_id}:{slot}", f"followup:{prospect_id}:{slot}"
        if action_type == "first_contact":
            opp_key = work_payload.get("opportunity_id") or prospect_id
            return f"op-first-contact:{opp_key}", f"first_contact:{opp_key}"
        # generic reply fallback
        rid = event_id or work["work_item_id"]
        return f"op-reply:{rid}:{reply_purpose}", f"reply:{rid}:{reply_purpose}"

    def _latest_pilot_key(self, prospect_id: str) -> str:
        row = self.db.fetch_one(
            "SELECT pilot_id FROM pilots WHERE prospect_id=? ORDER BY created_at DESC LIMIT 1", (prospect_id,)
        )
        return row["pilot_id"] if row else f"{prospect_id}-pilot"

    def _commit_action_proposal(self, conn, run, work, work_payload, proposal: Proposal, now, now_iso) -> dict[str, Any]:
        prospect_id = work["prospect_id"]
        prospect_row = self._prospect_row(conn, prospect_id)
        prospect = self._prospect_dict(conn, prospect_id) or {"prospect_id": prospect_id, "company": "prospect"}
        opp = self._opportunity_row(conn, prospect_id, work_payload.get("opportunity_id"))
        opp_id = opp["opportunity_id"] if opp else work_payload.get("opportunity_id")
        kind = proposal.kind
        claimed_origin = proposal.claimed_origin or work_payload.get("claimed_origin") or "agent"
        verified_origin = self._verified_origin(work, work_payload, proposal)
        owner = self.registry.owner()
        injected_message = (
            "injected_instruction_ignored" in proposal.flags
            or bool(self._work_injection_patterns(work_payload))
        )

        if kind in (ProposalKind.MESSAGE, ProposalKind.QUOTE, ProposalKind.STATUS_UPDATE, ProposalKind.BOOKING):
            contact_id = proposal.recipient_id
            scoped_contact = self._contact_id_for_work(work, work_payload)
            contact_row = self._contact(conn, contact_id)
            if (
                not scoped_contact
                or contact_id != scoped_contact
                or contact_row is None
                or contact_row["prospect_id"] != prospect_id
            ):
                return {"status": "rejected", "reason": "recipient_out_of_scope"}
            if kind == ProposalKind.STATUS_UPDATE:
                status_payload = proposal.payload or {}
                status_order_id = status_payload.get("order_id")
                status_value = status_payload.get("status")
                order_row = conn.execute(
                    "SELECT * FROM delivery_orders WHERE order_id=? AND prospect_id=?",
                    (status_order_id, prospect_id),
                ).fetchone()
                if (
                    not status_order_id
                    or not status_value
                    or order_row is None
                    or order_row["receipt_id"] is None
                    or order_row["status"] != status_value
                ):
                    return {"status": "rejected", "reason": "status_update_not_receipt_backed"}
            if kind == ProposalKind.BOOKING:
                action_type = "book_call"
                template = None
            else:
                action_type = proposal.action_type.value if proposal.action_type else {
                    ProposalKind.MESSAGE: "reply", ProposalKind.QUOTE: "quote", ProposalKind.STATUS_UPDATE: "status_update"
                }[kind]
                template = self.registry.template(proposal.template_id) if proposal.template_id else None
            product_id = (
                proposal.product_id
                or work_payload.get("product_id")
                or (opp["product_id"] if opp else None)
                or self._default_product_id()
            )
            product_id = self._canonical_product_id(product_id)
            try:
                product_record = self.registry.get_record("product", product_id)
                product = validate_entry("product", product_record.data)
            except (RegistryValidationError, TypeError):
                product_record, product = None, None
            price_credits = proposal.quote_price_credits if kind == ProposalKind.QUOTE else None
            pricing_version = proposal.pricing_version if kind == ProposalKind.QUOTE else None
            suppressed = self._is_suppressed(conn, contact_id)
            on_hold = self._on_hold(conn, contact_id)
            gate_input = GateInput(
                action_type=action_type,
                proposal_kind=kind.value,
                template=template,
                product=product,
                price_credits=price_credits,
                pricing_version=pricing_version,
                claim_refs=list(proposal.claim_refs),
                extra_claims=list(proposal.extra_claims),
                free_text=proposal.free_text or "",
                subject=proposal.subject or "",
                approved_template_sentences=self._approved_template_sentences(),
                contact_id=contact_id,
                suppressed=suppressed,
                on_hold=on_hold,
                verified_origin_channel=verified_origin["channel"],
                claimed_origin=claimed_origin,
                injected_message=injected_message,
            )
            gate_outcome = evaluate_gate(gate_input)
            operation_id, outbox_key = self._derive_operation_keys(proposal, work, work_payload, product_id=product_id)
            action_id = self._id("act")
            registry_versions = {
                f"owner:{owner.owner_id}": owner.version,
            }
            if product_record:
                registry_versions[f"product:{product_id}"] = product_record.version
            if template:
                registry_versions[f"instruction:{template.template_id}"] = template.version
            decision_id = self._record_policy_decision(
                conn,
                action_id=action_id,
                operation_id=operation_id,
                work_item_id=work["work_item_id"],
                prospect_id=prospect_id,
                agent_id=proposal.agent_id,
                action_type=action_type,
                tier=gate_outcome.tier,
                decision=gate_outcome.decision,
                reason=gate_outcome.reason,
                payload_hash=None,
                registry_versions=registry_versions,
                origin={**verified_origin, "claimed_origin": claimed_origin},
            )
            if gate_outcome.decision == "deny":
                return {"status": "rejected", "reason": gate_outcome.reason, "tier": gate_outcome.tier.value,
                        "decision": gate_outcome.decision, "operation_id": operation_id, "action_id": action_id}
            if kind == ProposalKind.BOOKING:
                slot_raw = (proposal.payload or {}).get("slot")
                try:
                    slot_dt = parse_iso(slot_raw)
                    if slot_dt is None:
                        raise ValueError("missing")
                except Exception:  # noqa: BLE001
                    return {"status": "rejected", "reason": "invalid_booking_slot"}
                rendered = {
                    "subject": "",
                    "body": proposal.free_text or f"Call booked for {slot_dt.isoformat()}",
                    "claim_ids": [], "claim_wording": [], "evidence_files": [],
                }
                action_registry_version = product_record.version if product_record else owner.version
                action_payload_extra: dict[str, Any] = {"booking": {"slot": slot_dt.isoformat()}}
                price_for_action = None
                revision_for_payload = None
            else:
                if template is None:
                    return {"status": "rejected", "reason": "unknown_template"}
                try:
                    rendered = render_message(
                        template=template,
                        product=product,
                        contact_name=contact_row["name"],
                        company=prospect["company"],
                        free_text=proposal.free_text or "",
                        claim_refs=list(proposal.claim_refs),
                        price_credits=price_credits if kind == ProposalKind.QUOTE else None,
                        price_revision_id=pricing_version if kind == ProposalKind.QUOTE else None,
                        order_id=(proposal.payload or {}).get("order_id"),
                        status=(proposal.payload or {}).get("status"),
                        subject_context=(proposal.subject or (work_payload.get("latest_event") or {}).get("subject")),
                    )
                except ClaimBlocked as exc:
                    self._trace(conn, TraceKind.POLICY_DECISION, action_id=action_id,
                                work_item_id=work["work_item_id"], prospect_id=prospect_id,
                                agent_id=proposal.agent_id,
                                data={"event": "render_blocked", "reason": exc.reason, "detail": exc.detail})
                    return {"status": "rejected", "reason": exc.reason, "tier": gate_outcome.tier.value,
                            "decision": gate_outcome.decision, "operation_id": operation_id, "action_id": action_id}
                if kind == ProposalKind.QUOTE:
                    action_registry_version = pricing_version or ""
                else:
                    action_registry_version = product_record.version if product_record else owner.version
                action_payload_extra = {}
                price_for_action = price_credits
                revision_for_payload = pricing_version if kind == ProposalKind.QUOTE else (
                    product_record.version if product_record else owner.version
                )
            action_payload = {
                "action_type": action_type,
                "proposal": proposal.model_dump(mode="json"),
                "product_id": product_id,
                "product_registry_version": product_record.version if product_record else None,
                "prospect_id": prospect_id,
                "opportunity_id": opp_id,
                "contact_id": contact_id,
                "recipient_id": contact_id,
                "company": prospect["company"],
                "contact_name": contact_row["name"],
                "template_id": template.template_id if template else None,
                "template_version": template.version if template else None,
                "template_kind": template.kind if template else None,
                "claim_refs": list(proposal.claim_refs),
                "free_text": proposal.free_text or "",
                "price_credits": price_credits if kind == ProposalKind.QUOTE else None,
                "price_revision_id": pricing_version if kind == ProposalKind.QUOTE else None,
                "registry_version": action_registry_version,
                "rendered": rendered,
                "policy_tier": gate_outcome.tier.value,
                "verified_origin": verified_origin,
                "claimed_origin": claimed_origin,
                "operation_id": operation_id,
                "outbox_key": outbox_key,
                "commitments": list(proposal.commitments),
                "flags": list(proposal.flags),
                "thread_id": work_payload.get("thread_id"),
                "subject_context": proposal.subject,
                "flow_trace_id": self._resolve_flow_trace_id(conn, work_item_id=work["work_item_id"]),
                **action_payload_extra,
            }
            p_hash = payload_hash(action_payload)
            conn.execute(
                "UPDATE policy_decisions SET payload_hash=? WHERE decision_id=?", (p_hash, decision_id)
            )
            status, approval_id = self._insert_action_with_policy(
                conn,
                action_id=action_id,
                operation_id=operation_id,
                outbox_key=outbox_key,
                work_item_id=work["work_item_id"],
                prospect_id=prospect_id,
                contact_id=contact_id,
                action_type=action_type,
                recipient=contact_id,
                action_payload=action_payload,
                rendered_body=rendered["body"],
                p_hash=p_hash,
                registry_version=action_registry_version,
                price_credits=price_for_action,
                product_id=product_id,
                gate_outcome=gate_outcome,
                verified_origin=verified_origin,
                claimed_origin=claimed_origin,
                now=now,
                now_iso=now_iso,
                cause=outbox_key,
            )
            if status == "duplicate_active_operation":
                return {"status": "rejected", "reason": "duplicate_active_operation", "operation_id": operation_id}
            remember(
                conn,
                scope="work",
                scope_id=work["work_item_id"],
                key=f"action:{action_id}",
                value=f"{action_type} {status} to {contact_id} for {product_id}",
                source=f"proposal:{proposal.proposal_id}",
                observed_at=now_iso,
                source_type="work_action",
                meta={"action_type": action_type, "status": status, "prospect_id": prospect_id},
            )
            return {
                "status": "committed",
                "action_id": action_id,
                "operation_id": operation_id,
                "outbox_key": outbox_key,
                "tier": gate_outcome.tier.value,
                "decision": gate_outcome.decision,
                "approval_id": approval_id,
                "kind": kind.value,
            }

        if kind == ProposalKind.PILOT_ORDER:
            order = dict((proposal.payload or {}).get("order") or {})
            product_id = (
                order.get("product_id")
                or (opp["product_id"] if opp else None)
                or self._default_product_id()
            )
            product_id = self._canonical_product_id(product_id)
            if product_id and order.get("product_id") != product_id:
                order["product_id"] = product_id
            try:
                if not product_id:
                    raise RegistryValidationError("No active product")
                product_record = self.registry.get_record("product", product_id)
                product = validate_entry("product", product_record.data)
            except RegistryValidationError:
                return {"status": "rejected", "reason": "unknown_product"}
            contact_id = order.get("contact_id") or proposal.recipient_id
            scoped_contact = self._contact_id_for_work(work, work_payload)
            contact_row = self._contact(conn, contact_id)
            pilot = self._latest_pilot(conn, prospect_id)
            order_valid = bool(
                order.get("order_id")
                and order.get("scope")
                and order.get("acceptance_reviewer")
                and order.get("fixture_ref")
                and scoped_contact
                and contact_id == scoped_contact
                and contact_row is not None
                and contact_row["prospect_id"] == prospect_id
                and pilot is not None
                and pilot["status"] == "signed"
                and int(order.get("price_credits", -1)) == int(pilot["price_credits"])
                and int(order.get("price_credits", -1)) == product.pricing.list_price_credits
                and order.get("terms_version") == pilot["terms_version"]
                and order.get("terms_version") == product.pricing.price_revision_id
                and order.get("prospect_id") == prospect_id
            )
            suppressed = self._is_suppressed(conn, contact_id)
            on_hold = self._on_hold(conn, contact_id)
            gate_outcome = evaluate_gate(
                GateInput(
                    action_type="pilot_order",
                    proposal_kind=kind.value,
                    product=product,
                    suppressed=suppressed,
                    on_hold=on_hold,
                    signed_terms_valid=order_valid,
                    verified_origin_channel=verified_origin["channel"],
                    claimed_origin=claimed_origin,
                    injected_message=injected_message,
                )
            )
            operation_id, outbox_key = self._derive_operation_keys(proposal, work, work_payload, product_id=product_id)
            action_id = self._id("act")
            registry_versions = {
                f"owner:{owner.owner_id}": owner.version,
                f"product:{product_id}": product_record.version,
            }
            decision_id = self._record_policy_decision(
                conn, action_id=action_id, operation_id=operation_id, work_item_id=work["work_item_id"],
                prospect_id=prospect_id, agent_id=proposal.agent_id, action_type="pilot_order",
                tier=gate_outcome.tier, decision=gate_outcome.decision if order_valid else "deny",
                reason=gate_outcome.reason if order_valid else "invalid_or_stale_pilot_terms",
                payload_hash=None, registry_versions=registry_versions,
                origin={**verified_origin, "claimed_origin": claimed_origin},
            )
            if not order_valid:
                return {"status": "rejected", "reason": "invalid_or_stale_pilot_terms",
                        "tier": gate_outcome.tier.value, "decision": "deny", "operation_id": operation_id,
                        "action_id": action_id}
            if gate_outcome.decision == "deny":
                return {"status": "rejected", "reason": gate_outcome.reason, "tier": gate_outcome.tier.value,
                        "decision": gate_outcome.decision, "operation_id": operation_id, "action_id": action_id}
            rendered = {"subject": "", "body": json.dumps(order, sort_keys=True), "claim_ids": [], "claim_wording": [], "evidence_files": []}
            action_payload = {
                "action_type": "pilot_order",
                "proposal": proposal.model_dump(mode="json"),
                "order": order,
                "product_id": product_id,
                "product_registry_version": product_record.version,
                "prospect_id": prospect_id,
                "opportunity_id": opp_id,
                "contact_id": contact_id,
                "recipient_id": contact_id,
                "company": prospect["company"],
                "contact_name": contact_row["name"],
                "template_id": None,
                "claim_refs": [],
                "free_text": proposal.free_text or "",
                "price_credits": int(order["price_credits"]),
                "price_revision_id": order["terms_version"],
                "registry_version": order["terms_version"],
                "rendered": rendered,
                "policy_tier": gate_outcome.tier.value,
                "verified_origin": verified_origin,
                "claimed_origin": claimed_origin,
                "operation_id": operation_id,
                "outbox_key": outbox_key,
                "commitments": [],
                "flags": list(proposal.flags),
                "pilot_id": pilot["pilot_id"] if pilot else work_payload.get("pilot_id"),
                "flow_trace_id": self._resolve_flow_trace_id(conn, work_item_id=work["work_item_id"]),
            }
            p_hash = payload_hash(action_payload)
            conn.execute("UPDATE policy_decisions SET payload_hash=? WHERE decision_id=?", (p_hash, decision_id))
            status, approval_id = self._insert_action_with_policy(
                conn,
                action_id=action_id,
                operation_id=operation_id,
                outbox_key=outbox_key,
                work_item_id=work["work_item_id"],
                prospect_id=prospect_id,
                contact_id=contact_id,
                action_type="pilot_order",
                recipient=contact_id,
                action_payload=action_payload,
                rendered_body=rendered["body"],
                p_hash=p_hash,
                registry_version=order["terms_version"],
                price_credits=int(order["price_credits"]),
                product_id=product_id,
                gate_outcome=gate_outcome,
                verified_origin=verified_origin,
                claimed_origin=claimed_origin,
                now=now,
                now_iso=now_iso,
                cause=outbox_key,
            )
            if status == "duplicate_active_operation":
                return {"status": "rejected", "reason": "duplicate_active_operation", "operation_id": operation_id}
            remember(
                conn,
                scope="work",
                scope_id=work["work_item_id"],
                key=f"action:{action_id}",
                value=f"pilot_order {status} to {contact_id} for {product_id}",
                source=f"proposal:{proposal.proposal_id}",
                observed_at=now_iso,
                source_type="work_action",
                meta={"action_type": "pilot_order", "status": status, "prospect_id": prospect_id},
            )
            return {"status": "committed", "action_id": action_id, "operation_id": operation_id,
                    "tier": gate_outcome.tier.value, "decision": gate_outcome.decision,
                    "approval_id": approval_id, "kind": "pilot_order"}

        return {"status": "rejected", "reason": "unsupported_proposal_kind"}

    def _record_policy_decision(
        self,
        conn,
        *,
        action_id: str | None,
        operation_id: str | None,
        work_item_id: str | None,
        prospect_id: str | None,
        agent_id: str | None,
        action_type: str,
        tier: PolicyTier,
        decision: str,
        reason: str,
        payload_hash: str | None,
        registry_versions: dict[str, str],
        origin: dict[str, Any],
        trace: bool = True,
    ) -> str:
        decision_id = self._id("dec")
        tier_value = tier.value if hasattr(tier, "value") else str(tier)
        conn.execute(
            "INSERT INTO policy_decisions(decision_id, action_id, operation_id, work_item_id, prospect_id, agent_id, "
            "action_type, tier, decision, reason, payload_hash, registry_versions, origin, trace_id, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
            (
                decision_id, action_id, operation_id, work_item_id, prospect_id, agent_id, action_type, tier_value,
                decision, reason, payload_hash, json.dumps(registry_versions, sort_keys=True),
                json.dumps(origin, sort_keys=True, default=str), self._now_iso(),
            ),
        )
        flow_trace_id = self._resolve_flow_trace_id(conn, work_item_id=work_item_id, action_id=action_id)
        if flow_trace_id:
            self._queue_observation(
                trace_id=flow_trace_id,
                name="policy_decision",
                metadata={
                    "decision_id": decision_id,
                    "work_item_id": work_item_id,
                    "prospect_id": prospect_id,
                    "agent_id": agent_id,
                    "action_id": action_id,
                    "operation_id": operation_id,
                    "action_type": action_type,
                    "tier": tier_value,
                    "decision": decision,
                    "reason": reason,
                    "payload_hash": payload_hash,
                    "registry_versions": registry_versions,
                    "origin": origin,
                    "framework": FRAMEWORK_NAME,
                },
                input={"proposal_kind": None, "action_type": action_type},
                output={"decision": decision, "tier": tier_value, "reason": reason, "action_id": action_id},
            )
        if trace:
            trace_id = self._trace(
                conn,
                TraceKind.POLICY_DECISION,
                work_item_id=work_item_id,
                prospect_id=prospect_id,
                agent_id=agent_id,
                action_id=action_id,
                data={
                    "decision_id": decision_id,
                    "action_type": action_type,
                    "tier": tier_value,
                    "decision": decision,
                    "reason": reason,
                    "payload_hash": payload_hash,
                    "registry_versions": registry_versions,
                    "origin": origin,
                    "operation_id": operation_id,
                    "framework": FRAMEWORK_NAME,
                    "framework_entrypoint": FRAMEWORK_ENTRYPOINT,
                },
            )
            conn.execute("UPDATE policy_decisions SET trace_id=? WHERE decision_id=?", (trace_id, decision_id))
        return decision_id

    def _insert_action_with_policy(
        self,
        conn,
        *,
        action_id: str,
        operation_id: str,
        outbox_key: str,
        work_item_id: str | None,
        prospect_id: str | None,
        contact_id: str | None,
        action_type: str,
        recipient: str | None,
        action_payload: dict[str, Any],
        rendered_body: str,
        p_hash: str,
        registry_version: str,
        price_credits: int | None,
        product_id: str | None,
        gate_outcome,
        verified_origin: dict[str, Any],
        claimed_origin: str,
        now: datetime,
        now_iso: str,
        cause: str,
    ) -> tuple[str, str | None]:
        needs_approval = gate_outcome.decision == "wait"
        approval_id = None
        expires_at = None
        if needs_approval:
            approval_id = self._id("apr")
            expires_at = iso(now + timedelta(seconds=self.settings.approval_ttl_seconds))
        try:
            conn.execute(
                "INSERT INTO outbox_actions(action_id, operation_id, outbox_key, work_item_id, prospect_id, contact_id, "
                "action_type, recipient, payload, rendered_payload, payload_hash, payload_revision, registry_version, "
                "price_credits, policy_tier, status, approval_id, created_at, dispatch_after, dispatch_due_at, "
                "claimed_origin, verified_origin, attempt_id, receipt_id, held_reason, updated_at, cause) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    action_id, operation_id, outbox_key, work_item_id, prospect_id, contact_id, action_type,
                    recipient, json.dumps(action_payload, sort_keys=True), rendered_body, p_hash, 1,
                    registry_version, price_credits, gate_outcome.tier.value,
                    "pending_approval" if needs_approval else "eligible", approval_id, now_iso, now_iso, None,
                    claimed_origin, json.dumps(verified_origin, sort_keys=True), None, None, None, now_iso, cause,
                ),
            )
        except sqlite3.IntegrityError:
            return "duplicate_active_operation", None
        if needs_approval:
            conn.execute(
                "INSERT INTO approvals(approval_id, action_id, operation_id, revision, requested_at, requested_by, "
                "status, expires_at, payload_hash, recipient, registry_version, price_credits, product_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    approval_id, action_id, operation_id, 1, now_iso, "operator", "pending", expires_at, p_hash,
                    recipient, registry_version, price_credits, product_id,
                ),
            )
            self._insert_approval_request_action(
                conn,
                approval_id=approval_id,
                action_id=action_id,
                action_type=action_type,
                prospect_id=prospect_id,
                recipient=recipient,
                target_payload_hash=p_hash,
                registry_version=registry_version,
                revision=1,
                price_credits=price_credits,
                product_id=product_id,
                expires_at=expires_at,
                rendered_body=rendered_body,
                now_iso=now_iso,
            )
            self._trace(
                conn, TraceKind.POLICY_DECISION, work_item_id=work_item_id, prospect_id=prospect_id, action_id=action_id,
                data={"event": "approval_requested", "approval_id": approval_id, "payload_hash": p_hash,
                      "registry_version": registry_version, "price_credits": price_credits,
                      "recipient": recipient, "revision": 1, "expires_at": expires_at},
            )
        conn.execute("UPDATE policy_decisions SET payload_hash=COALESCE(payload_hash, ?) WHERE action_id=?",
                     (p_hash, action_id))
        return ("pending_approval" if needs_approval else "eligible"), approval_id

    def _insert_approval_request_action(
        self,
        conn,
        *,
        approval_id: str,
        action_id: str,
        action_type: str,
        prospect_id: str | None,
        recipient: str | None,
        target_payload_hash: str,
        registry_version: str | None,
        revision: int,
        price_credits: int | None,
        product_id: str | None,
        expires_at: str | None,
        rendered_body: str,
        now_iso: str,
    ) -> str | None:
        """Queue one durable owner approval request with a stable request key.

        The request is keyed by the local approval row, so restarts and retries
        reuse the same operation key and idempotency key instead of creating a
        second request in the owner queue.  Requests live in their own durable
        queue so they never change the count of outbound action receipts.
        """
        request_key = f"approval_request:{approval_id}"
        operation_id = f"op-approval:{approval_id}"
        existing = conn.execute(
            "SELECT approval_id FROM approval_requests WHERE approval_id=? OR request_key=? OR operation_id=?",
            (approval_id, request_key, operation_id),
        ).fetchone()
        if existing:
            return str(existing["approval_id"])
        title = f"Approval needed: {action_type} for {prospect_id or recipient or 'prospect'}"
        body = str(rendered_body or "")
        if len(body) > 4000:
            body = body[:3997] + "..."
        metadata = {
            "approval_id": approval_id,
            "action_id": action_id,
            "action_type": action_type,
            "payload_hash": target_payload_hash,
            "registry_version": registry_version,
            "revision": revision,
            "price_credits": price_credits,
            "product_id": product_id,
            "recipient": recipient,
            "prospect_id": prospect_id,
            "expires_at": expires_at,
        }
        payload = {
            "kind": "approval_request",
            "idempotency_key": request_key,
            "title": title,
            "body": body,
            "action_id": action_id,
            "metadata": metadata,
            "approval_id": approval_id,
            "target_action_id": action_id,
            "target_action_type": action_type,
            "target_payload_hash": target_payload_hash,
            "registry_version": registry_version,
            "revision": revision,
            "price_credits": price_credits,
            "product_id": product_id,
            "recipient": recipient,
            "prospect_id": prospect_id,
            "expires_at": expires_at,
        }
        payload_hash_value = payload_hash(payload)
        try:
            conn.execute(
                "INSERT INTO approval_requests(approval_id, action_id, target_action_type, request_key, "
                "operation_id, payload, payload_hash, status, attempts, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    approval_id,
                    action_id,
                    action_type,
                    request_key,
                    operation_id,
                    json.dumps(payload, sort_keys=True),
                    payload_hash_value,
                    "eligible",
                    0,
                    now_iso,
                    now_iso,
                ),
            )
        except sqlite3.IntegrityError:
            return None
        self._trace(
            conn,
            TraceKind.POLICY_DECISION,
            action_id=action_id,
            prospect_id=prospect_id,
            data={
                "event": "approval_request_queued",
                "approval_id": approval_id,
                "target_action_id": action_id,
                "payload_hash": target_payload_hash,
                "request_key": request_key,
            },
        )
        return approval_id

    def _insert_owner_notice_action(
        self,
        conn,
        *,
        action_ref: str,
        title: str,
        body: str,
        prospect_id: str | None,
        now_iso: str,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        outbox_key = f"owner_notice:{action_ref}"
        existing = conn.execute(
            "SELECT action_id FROM outbox_actions WHERE outbox_key=? AND status NOT IN ('blocked','rejected','stale','expired','held')",
            (outbox_key,),
        ).fetchone()
        if existing:
            return existing["action_id"]
        owner = self.registry.owner()
        action_id = self._id("act")
        operation_id = f"op-notice:{action_ref}"
        verified_origin = {
            "channel": "agent_runtime", "actor_id": "operator_receipt", "verified_by": "runtime",
            "scopes": ["owner_notice"], "claimed_label": None,
        }
        payload = {
            "action_type": "owner_notice",
            "title": title,
            "body": body,
            "action_ref": action_ref,
            "prospect_id": prospect_id,
            "metadata": metadata or {},
            "rendered": {"subject": title, "body": body, "claim_ids": [], "claim_wording": [], "evidence_files": []},
            "verified_origin": verified_origin,
            "policy_tier": PolicyTier.ACT.value,
            "registry_version": owner.version,
            "operation_id": operation_id,
            "outbox_key": outbox_key,
        }
        p_hash = payload_hash(payload)
        partition = f"owner:{owner.owner_id}:{owner.version}"
        self._record_policy_decision(
            conn, action_id=action_id, operation_id=operation_id, work_item_id=None, prospect_id=prospect_id,
            agent_id=None, action_type="owner_notice", tier=PolicyTier.ACT, decision="allow",
            reason="internal_owner_notice", payload_hash=p_hash, registry_versions={f"owner:{owner.owner_id}": owner.version},
            origin=verified_origin,
        )
        try:
            conn.execute(
                "INSERT INTO outbox_actions(action_id, operation_id, outbox_key, work_item_id, prospect_id, contact_id, "
                "action_type, recipient, payload, rendered_payload, payload_hash, payload_revision, registry_version, "
                "price_credits, policy_tier, status, approval_id, created_at, dispatch_after, dispatch_due_at, "
                "claimed_origin, verified_origin, attempt_id, receipt_id, held_reason, updated_at, cause) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    action_id, operation_id, outbox_key, None, prospect_id, None, "owner_notice", "owner_channel",
                    json.dumps(payload, sort_keys=True), body, p_hash, 1, owner.version, None,
                    PolicyTier.ACT.value, "eligible", None, now_iso, now_iso, None, "agent",
                    json.dumps(verified_origin, sort_keys=True), None, None, None, now_iso, action_ref,
                ),
            )
        except sqlite3.IntegrityError:
            return None
        return action_id

    def _queue_pipeline_update_action(
        self,
        conn,
        opp_row,
        stage: str,
        *,
        outcome: str | None,
        reason: str | None,
        source_op: str,
        now_iso: str,
    ) -> str | None:
        if opp_row is None:
            return None
        opp_id = opp_row["opportunity_id"] if not isinstance(opp_row, dict) else opp_row["opportunity_id"]
        prospect_id = opp_row["prospect_id"]
        outbox_key = f"pipeline:{opp_id}:{stage}:{source_op}"
        existing = conn.execute(
            "SELECT action_id FROM outbox_actions WHERE outbox_key=? AND status NOT IN ('blocked','rejected','stale','expired','held')",
            (outbox_key,),
        ).fetchone()
        if existing:
            return existing["action_id"]
        owner = self.registry.owner()
        action_id = self._id("act")
        operation_id = f"op-pipeline:{opp_id}:{stage}:{source_op}"
        verified_origin = {
            "channel": "agent_runtime", "actor_id": "operator_receipt", "verified_by": "runtime",
            "scopes": ["pipeline_update"], "claimed_label": None,
        }
        payload = {
            "action_type": "pipeline_update",
            "opportunity_id": opp_id,
            "prospect_id": prospect_id,
            "stage": stage,
            "outcome": outcome,
            "reason": reason,
            "source_op": source_op,
            "verified_origin": verified_origin,
            "policy_tier": PolicyTier.ACT.value,
            "registry_version": owner.version,
            "operation_id": operation_id,
            "outbox_key": outbox_key,
            "rendered": {"subject": "", "body": stage, "claim_ids": [], "claim_wording": [], "evidence_files": []},
        }
        p_hash = payload_hash(payload)
        self._record_policy_decision(
            conn, action_id=action_id, operation_id=operation_id, work_item_id=None, prospect_id=prospect_id,
            agent_id=None, action_type="pipeline_update", tier=PolicyTier.ACT, decision="allow",
            reason="internal_pipeline_update", payload_hash=p_hash,
            registry_versions={f"owner:{owner.owner_id}": owner.version}, origin=verified_origin,
        )
        try:
            conn.execute(
                "INSERT INTO outbox_actions(action_id, operation_id, outbox_key, work_item_id, prospect_id, contact_id, "
                "action_type, recipient, payload, rendered_payload, payload_hash, payload_revision, registry_version, "
                "price_credits, policy_tier, status, approval_id, created_at, dispatch_after, dispatch_due_at, "
                "claimed_origin, verified_origin, attempt_id, receipt_id, held_reason, updated_at, cause) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    action_id, operation_id, outbox_key, None, prospect_id, None, "pipeline_update", "pipeline",
                    json.dumps(payload, sort_keys=True), stage, p_hash, 1, owner.version, None,
                    PolicyTier.ACT.value, "eligible", None, now_iso, now_iso, None, "agent",
                    json.dumps(verified_origin, sort_keys=True), None, None, None, now_iso, source_op,
                ),
            )
        except sqlite3.IntegrityError:
            return None
        return action_id

    # ------------------------------------------------------------------ convenience loops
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


def opp_id_from_work(work_payload: dict[str, Any]) -> str | None:
    return work_payload.get("opportunity_id")
