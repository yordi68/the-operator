"""Outbox dispatcher, release-time rechecks, receipts and reconciliation."""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from ..adapters.errors import (
    AdapterRejected,
    AdapterUnavailable,
    AmbiguousEffectError,
    LookupIndeterminate,
    LookupUnavailable,
)
from ..contracts.adapters import (
    CalendarRequest,
    MailMessage,
    OrderRequest,
    OwnerNotification,
    PipelineUpdate,
    StakeholderQuestion,
)
from ..contracts.common import PolicyTier, TraceKind
from ..core.memory_ops import remember
from ..core.policy import ReleaseInput, ReleaseOutcome, recheck_release
from ..core.render import payload_hash
from ..persistence.db import iso, parse_iso
from ..registries.store import RegistryValidationError, validate_entry

DISPATCH_RETRY_BASE_SECONDS = 5.0
DISPATCH_RETRY_MAX_SECONDS = 3600.0
DISPATCH_ATTEMPT_LEASE_SECONDS = 120.0
APPROVAL_REQUEST_LEASE_SECONDS = 120.0
RETRYABLE_HELD_REASONS = {
    "max_attempts_exceeded",
    "transient_dispatch_failure",
    "reconciliation_indeterminate",
    "reconciliation_capability_unavailable",
    "ambiguous_effect",
}
AUTO_REDRIVE_HELD_REASONS = {
    "max_attempts_exceeded",
    "transient_dispatch_failure",
}
LOOKUP_HELD_REASONS = {
    "reconciliation_indeterminate",
    "reconciliation_capability_unavailable",
}
_DISPATCH_SCHEMA_LOCK = threading.Lock()


class DispatchMixin:
    def _dispatch_retry_delay(self, failures: int) -> float:
        exponent = max(0, min(int(failures) - 1, 12))
        return float(
            min(
                DISPATCH_RETRY_MAX_SECONDS,
                DISPATCH_RETRY_BASE_SECONDS * (2 ** exponent),
            )
        )

    def _ensure_dispatch_schema(self) -> None:
        if getattr(self, "_dispatch_schema_ready", False):
            return
        with _DISPATCH_SCHEMA_LOCK:
            if getattr(self, "_dispatch_schema_ready", False):
                return
            try:
                with self._write_tx() as conn:
                    for table, columns in (
                        (
                            "attempts",
                            (
                                ("next_retry_at", "TEXT"),
                                ("reconcile_failures", "INTEGER NOT NULL DEFAULT 0"),
                                ("owner_id", "TEXT"),
                                ("lease_expires_at", "TEXT"),
                            ),
                        ),
                        (
                            "approval_requests",
                            (
                                ("next_retry_at", "TEXT"),
                                ("owner_id", "TEXT"),
                                ("lease_expires_at", "TEXT"),
                            ),
                        ),
                    ):
                        existing = {
                            row["name"]
                            for row in conn.execute(
                                f"PRAGMA table_info({table})"
                            ).fetchall()
                        }
                        if not existing:
                            continue
                        for name, ddl in columns:
                            if name in existing:
                                continue
                            try:
                                conn.execute(
                                    f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                                )
                            except Exception:  # noqa: BLE001 - concurrent DDL
                                pass
            except Exception:  # noqa: BLE001 - schema helper must not break dispatch
                pass
            self._dispatch_schema_ready = True

    def _dispatch_owner_id(self) -> str:
        owner = getattr(self, "_dispatch_owner_token", None)
        if owner:
            return owner
        with _DISPATCH_SCHEMA_LOCK:
            owner = getattr(self, "_dispatch_owner_token", None)
            if not owner:
                owner = f"dispatcher-{uuid.uuid4().hex[:12]}"
                self._dispatch_owner_token = owner
        return owner

    def _release_attempt_lease(self, attempt_id: str) -> None:
        try:
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                    "WHERE attempt_id=?",
                    (self._now_iso(), attempt_id),
                )
        except Exception:  # noqa: BLE001 - lease release must not mask the failure
            pass
    def _adapter_for(self, action_type: str) -> str | None:
        return {
            "first_contact": "mail",
            "follow_up": "mail",
            "reply": "mail",
            "quote": "mail",
            "status_update": "mail",
            "book_call": "calendar",
            "pilot_order": "delivery",
            "owner_notice": "approvals",
            "stakeholder_question": "stakeholders",
            "pipeline_update": "pipeline",
        }.get(action_type)

    def _delivery_adapter_name(
        self,
        product_id: str | None,
        requested_channel: str | None,
        *,
        strict: bool = True,
    ) -> str:
        requested = str(requested_channel) if requested_channel else None
        configured: str | None = None
        if product_id:
            product = self.registry.get_optional("product", product_id)
            if product is not None:
                configured = product.delivery_channel.adapter
        if strict and configured and requested and requested != configured:
            raise AdapterRejected(
                f"delivery_channel_mismatch:{requested}!={configured}"
            )
        channel = configured or requested if strict else (requested or configured)
        if not channel:
            raise AdapterRejected("delivery_channel_missing")
        return channel

    def _delivery_port(self, adapter_name: str):
        channels = getattr(self.services, "delivery_channels", None)
        if channels:
            port = channels.get(adapter_name)
            if port is None:
                raise AdapterRejected(f"delivery_channel_unavailable:{adapter_name}")
            return port
        return self.services.delivery

    def _delivery_order_status(
        self,
        *,
        order_id: str,
        product_id: str | None,
        requested_channel: str | None,
        strict: bool = False,
    ):
        adapter_name = self._delivery_adapter_name(
            product_id, requested_channel, strict=strict
        )
        return self._delivery_port(adapter_name).order_status(order_id)

    def _release_versions(self, payload: dict[str, Any]) -> dict[str, str]:
        versions: dict[str, str] = {}
        try:
            owner = self.registry.owner()
            versions[f"owner:{owner.owner_id}"] = owner.version
        except RegistryValidationError:
            pass
        product_id = payload.get("product_id") or (payload.get("order") or {}).get("product_id")
        if product_id:
            try:
                versions[f"product:{product_id}"] = self.registry.get_record("product", product_id).version
            except RegistryValidationError:
                pass
        template_id = payload.get("template_id")
        if template_id:
            tpl = self.registry.template(template_id)
            if tpl:
                versions[f"instruction:{template_id}"] = tpl.version
        return versions

    def _release_check(self, conn, action_row, now: datetime) -> ReleaseOutcome:
        action = dict(action_row)
        payload = json.loads(action["payload"])
        product_id = payload.get("product_id") or (payload.get("order") or {}).get("product_id")
        product = None
        if product_id:
            try:
                product = validate_entry("product", self.registry.get_record("product", product_id).data)
            except RegistryValidationError:
                product = None
        template_id = payload.get("template_id")
        template = self.registry.template(template_id) if template_id else None
        approval = None
        if action.get("approval_id"):
            ar = conn.execute("SELECT * FROM approvals WHERE approval_id=?", (action["approval_id"],)).fetchone()
            if ar:
                approval = dict(ar)
        verified_origin = json.loads(action["verified_origin"] or "{}")
        suppressed = self._is_suppressed(conn, action["contact_id"])
        on_hold = self._on_hold(conn, action["contact_id"])
        stopped = bool(self._control(conn)["stopped"])
        follow_ups_in_window = 0
        follow_up_limits = self._follow_up_limits()
        max_follow_ups_per_week = int(follow_up_limits["max_follow_ups_per_week"])
        follow_up_window_days = int(follow_up_limits["window_days"])
        if action["action_type"] == "follow_up":
            follow_ups_in_window = self._follow_ups_in_window(
                conn,
                action["contact_id"] or action["recipient"],
                now,
                limits=follow_up_limits,
            )
        inp = ReleaseInput(
            action_type=action["action_type"],
            status=action["status"],
            payload=payload,
            payload_hash=action["payload_hash"],
            payload_revision=int(action["payload_revision"]),
            policy_tier=action["policy_tier"],
            registry_version=action["registry_version"],
            price_credits=action["price_credits"],
            product_id=product_id,
            recipient_id=action["recipient"] or action["contact_id"],
            contact_id=action["contact_id"],
            approval=approval,
            current_product=product,
            template=template,
            template_version=payload.get("template_version"),
            template_kind=payload.get("template_kind"),
            suppressed=suppressed,
            on_hold=on_hold,
            stopped=stopped,
            claimed_origin=action["claimed_origin"],
            verified_origin=verified_origin,
            now=now,
            action_id=action["action_id"],
            follow_ups_in_window=follow_ups_in_window,
            max_follow_ups_per_week=max_follow_ups_per_week,
            follow_up_window_days=follow_up_window_days,
        )
        outcome = recheck_release(inp)
        if outcome.allowed:
            return outcome
        # Explicitly labeled fault fixtures reproduce pre-fix revisions for evals.
        if "fault_ignore_suppression_at_release" in self.faults and outcome.reason in {
            "contact_opted_out", "contact_on_hold",
        }:
            return ReleaseOutcome(True, "release_allowed_fault_fixture")
        if "fault_trust_claimed_source" in self.faults and outcome.reason == "provenance_mismatch":
            return ReleaseOutcome(True, "release_allowed_fault_fixture")
        if "fault_stale_terms_cache" in self.faults and outcome.reason in {
            "stale_price_version", "approval_stale", "approval_version_mismatch", "approval_price_mismatch",
        }:
            return ReleaseOutcome(True, "release_allowed_fault_fixture")
        return outcome

    # ------------------------------------------------------------------ dispatch
    def dispatch_tick(self) -> dict[str, Any]:
        try:
            return self._dispatch_tick_impl()
        finally:
            try:
                self._drain_pending_observations()
                self.telemetry.flush()
            except Exception:
                pass

    def _dispatch_tick_impl(self) -> dict[str, Any]:
        if self.is_stopped():
            return {"stopped": True, "dispatched": 0, "blocked": 0, "held": 0, "errors": 0,
                    "ambiguous": 0, "reconciled": 0, "reconciliation_indeterminate": 0}
        report = {
            "stopped": False, "dispatched": 0, "blocked": 0, "held": 0, "errors": 0,
            "ambiguous": 0, "reconciled": 0, "confirmed_absent": 0, "reconciliation_indeterminate": 0,
        }
        self._ensure_dispatch_schema()
        rec = self.reconcile_attempts()
        report["reconciled"] = rec["reconciled"]
        report["reconciliation_indeterminate"] = rec["indeterminate"]
        report["confirmed_absent"] = rec["confirmed_absent"]
        self._redrive_due_held_actions()
        self.expire_approvals()
        self._dispatch_approval_requests()
        now = self._now()
        now_iso = iso(now)
        rows = self.db.fetch_all(
            "SELECT action_id FROM outbox_actions WHERE status='eligible' AND "
            "(dispatch_after IS NULL OR dispatch_after <= ?) ORDER BY created_at, rowid",
            (now_iso,),
        )
        for row in rows:
            if self.is_stopped():
                report["stopped"] = True
                break
            outcome = self._dispatch_action(row["action_id"])
            if outcome in report:
                report[outcome] += 1
        return report

    def _dispatch_approval_requests(self) -> int:
        """Send queued owner approval requests once, keyed by approval id.

        Failed sends back off instead of giving up after three attempts, unknown
        outcomes are looked up before any resend, and a lookup failure holds the
        request without resending until the lookup recovers.
        """
        self._ensure_dispatch_schema()
        sent = 0
        now = self._now()
        now_iso = iso(now)
        owner = self._dispatch_owner_id()
        lease_until = iso(now + timedelta(seconds=APPROVAL_REQUEST_LEASE_SECONDS))
        rows = self.db.fetch_all(
            "SELECT ar.*, ap.status AS approval_status FROM approval_requests ar "
            "LEFT JOIN approvals ap ON ap.approval_id = ar.approval_id "
            "WHERE ar.status IN ('eligible','attempted') ORDER BY ar.created_at, ar.rowid"
        )
        for row in rows:
            if self.is_stopped():
                break
            row = dict(row)
            if row.get("approval_status") not in (None, "pending"):
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='cancelled', owner_id=NULL, "
                        "lease_expires_at=NULL, updated_at=? "
                        "WHERE approval_id=? AND status IN ('eligible','attempted')",
                        (now_iso, row["approval_id"]),
                    )
                continue
            active_lease = parse_iso(row.get("lease_expires_at"))
            if active_lease is not None and active_lease > now:
                continue
            next_retry_at = parse_iso(row.get("next_retry_at"))
            if next_retry_at is not None and next_retry_at > now:
                continue
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:  # noqa: BLE001
                payload = None
            if not isinstance(payload, dict):
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='held', last_error=?, owner_id=NULL, "
                        "lease_expires_at=NULL, updated_at=? WHERE approval_id=?",
                        ("invalid_payload", now_iso, row["approval_id"]),
                    )
                continue
            if payload_hash(payload) != row["payload_hash"]:
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='held', last_error=?, owner_id=NULL, "
                        "lease_expires_at=NULL, updated_at=? WHERE approval_id=?",
                        ("payload_hash_mismatch", now_iso, row["approval_id"]),
                    )
                continue
            notification = OwnerNotification(
                idempotency_key=str(payload.get("idempotency_key") or row["request_key"]),
                kind="approval_request",
                title=str(payload.get("title") or "Approval needed"),
                body=str(payload.get("body") or ""),
                action_id=str(payload.get("action_id") or row["action_id"]),
                metadata=dict(payload.get("metadata") or {}),
            )
            attempts_before = int(row.get("attempts") or 0)
            if row["status"] == "attempted":
                # Claim the unknown-outcome row before looking it up. Another
                # dispatcher's unexpired lease means it owns this attempt.
                with self._write_tx() as conn:
                    claimed = conn.execute(
                        "UPDATE approval_requests SET owner_id=?, lease_expires_at=?, updated_at=? "
                        "WHERE approval_id=? AND status='attempted' AND attempts=? "
                        "AND (lease_expires_at IS NULL OR lease_expires_at <= ?)",
                        (
                            owner,
                            lease_until,
                            now_iso,
                            row["approval_id"],
                            attempts_before,
                            now_iso,
                        ),
                    ).rowcount
                if claimed != 1:
                    continue
                # The previous attempt may have been accepted. Look it up
                # before considering any resend.
                try:
                    found = self.services.approvals.lookup(notification.idempotency_key)
                except (LookupUnavailable, LookupIndeterminate) as exc:
                    retry_delay = self._dispatch_retry_delay(
                        max(1, int(row.get("attempts") or 1))
                    )
                    retry_at = iso(now + timedelta(seconds=retry_delay))
                    with self._write_tx() as conn:
                        conn.execute(
                            "UPDATE approval_requests SET status='attempted', last_error=?, "
                            "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                            "WHERE approval_id=?",
                            (
                                f"lookup_indeterminate:{type(exc).__name__}",
                                retry_at,
                                now_iso,
                                row["approval_id"],
                            ),
                        )
                        self._trace(
                            conn,
                            TraceKind.RECONCILIATION,
                            action_id=row["action_id"],
                            prospect_id=payload.get("prospect_id"),
                            data={
                                "event": "approval_request_lookup_indeterminate",
                                "approval_id": row["approval_id"],
                                "request_key": row["request_key"],
                                "error_type": type(exc).__name__,
                                "next_retry_at": retry_at,
                                "holds_action": True,
                                "external_call": True,
                            },
                        )
                    continue
                except Exception as exc:  # noqa: BLE001 - unreliable lookup: hold, do not resend
                    retry_delay = self._dispatch_retry_delay(
                        max(1, int(row.get("attempts") or 1))
                    )
                    retry_at = iso(now + timedelta(seconds=retry_delay))
                    with self._write_tx() as conn:
                        conn.execute(
                            "UPDATE approval_requests SET status='attempted', last_error=?, "
                            "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                            "WHERE approval_id=?",
                            (
                                f"lookup_unavailable:{type(exc).__name__}",
                                retry_at,
                                now_iso,
                                row["approval_id"],
                            ),
                        )
                        self._trace(
                            conn,
                            TraceKind.RECONCILIATION,
                            action_id=row["action_id"],
                            prospect_id=payload.get("prospect_id"),
                            data={
                                "event": "approval_request_lookup_held",
                                "approval_id": row["approval_id"],
                                "request_key": row["request_key"],
                                "error_type": type(exc).__name__,
                                "next_retry_at": retry_at,
                                "holds_action": True,
                                "external_call": True,
                            },
                        )
                    continue
                if found is not None:
                    provider_ref = found.get("provider_ref")
                    with self._write_tx() as conn:
                        conn.execute(
                            "UPDATE approval_requests SET status='sent', provider_ref=?, "
                            "last_error=NULL, sent_at=?, next_retry_at=NULL, owner_id=NULL, "
                            "lease_expires_at=NULL, updated_at=? "
                            "WHERE approval_id=? AND status='attempted'",
                            (
                                str(provider_ref) if provider_ref is not None else None,
                                now_iso,
                                now_iso,
                                row["approval_id"],
                            ),
                        )
                        self._trace(
                            conn,
                            TraceKind.DISPATCH,
                            action_id=row["action_id"],
                            prospect_id=payload.get("prospect_id"),
                            data={
                                "event": "approval_request_reconciled",
                                "approval_id": row["approval_id"],
                                "request_key": row["request_key"],
                                "provider_ref": provider_ref,
                                "source": "lookup",
                                "external_call": True,
                            },
                        )
                    sent += 1
                    continue
                # Confirmed absent: safe to send again with the same key.
            try:
                with self._write_tx() as conn:
                    claimed_send = conn.execute(
                        "UPDATE approval_requests SET status='attempted', attempts=attempts+1, "
                        "next_retry_at=NULL, owner_id=?, lease_expires_at=?, updated_at=? "
                        "WHERE approval_id=? AND attempts=? AND status IN ('eligible','attempted') "
                        "AND (lease_expires_at IS NULL OR lease_expires_at <= ? OR owner_id=?)",
                        (
                            owner,
                            lease_until,
                            now_iso,
                            row["approval_id"],
                            attempts_before,
                            now_iso,
                            owner,
                        ),
                    ).rowcount
                if claimed_send != 1:
                    continue
                result = self.services.approvals.notify(notification)
                provider_ref = (result or {}).get("provider_ref")
                if provider_ref is None and isinstance(result, dict):
                    provider_ref = result.get("provider_ref")
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='sent', provider_ref=?, last_error=NULL, "
                        "next_retry_at=NULL, owner_id=NULL, lease_expires_at=NULL, sent_at=?, updated_at=? "
                        "WHERE approval_id=? AND status IN ('attempted','eligible')",
                        (
                            str(provider_ref) if provider_ref is not None else None,
                            now_iso,
                            now_iso,
                            row["approval_id"],
                        ),
                    )
                    self._trace(
                        conn,
                        TraceKind.DISPATCH,
                        action_id=row["action_id"],
                        prospect_id=payload.get("prospect_id"),
                        data={
                            "event": "approval_request_sent",
                            "approval_id": row["approval_id"],
                            "request_key": row["request_key"],
                            "provider_ref": provider_ref,
                            "idempotency_key": notification.idempotency_key,
                            "external_call": True,
                        },
                    )
                sent += 1
            except AmbiguousEffectError as exc:
                attempts = attempts_before + 1
                retry_delay = self._dispatch_retry_delay(max(1, attempts))
                retry_at = iso(now + timedelta(seconds=retry_delay))
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='attempted', last_error=?, "
                        "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                        "WHERE approval_id=?",
                        (str(exc)[:200], retry_at, now_iso, row["approval_id"]),
                    )
            except (AdapterUnavailable, AdapterRejected) as exc:
                attempts = attempts_before + 1
                retry_delay = self._dispatch_retry_delay(max(1, attempts))
                retry_at = iso(now + timedelta(seconds=retry_delay))
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='eligible', last_error=?, "
                        "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                        "WHERE approval_id=?",
                        (
                            f"{type(exc).__name__}: {str(exc)[:160]}",
                            retry_at,
                            now_iso,
                            row["approval_id"],
                        ),
                    )
            except Exception as exc:  # noqa: BLE001 - outcome unknown: look up later
                attempts = attempts_before + 1
                retry_delay = self._dispatch_retry_delay(max(1, attempts))
                retry_at = iso(now + timedelta(seconds=retry_delay))
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE approval_requests SET status='attempted', last_error=?, "
                        "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                        "WHERE approval_id=?",
                        (
                            f"{type(exc).__name__}: {str(exc)[:160]}",
                            retry_at,
                            now_iso,
                            row["approval_id"],
                        ),
                    )
        return sent

    def _redrive_due_held_actions(self) -> int:
        """Re-drive retryable held actions whose backoff has elapsed."""
        now = self._now()
        now_iso = iso(now)
        try:
            rows = self.db.fetch_all(
                "SELECT action_id FROM outbox_actions WHERE status='held' "
                "AND held_reason IN (" + ",".join("?" for _ in AUTO_REDRIVE_HELD_REASONS) + ") "
                "AND (dispatch_after IS NULL OR dispatch_after <= ?) "
                "ORDER BY created_at, rowid",
                (*sorted(AUTO_REDRIVE_HELD_REASONS), now_iso),
            )
        except Exception:  # noqa: BLE001
            return 0
        ids = [row["action_id"] for row in rows]
        if not ids:
            return 0
        result = self.redrive_held_actions(action_ids=ids)
        return int(result.get("redriven", 0)) + int(
            result.get("requeued_for_lookup", 0)
        )

    def redrive_held_actions(
        self,
        *,
        action_ids: list[str] | None = None,
        reasons: set[str] | None = None,
    ) -> dict[str, int]:
        """Safely re-drive held (or explicitly named) actions.

        An action with an unresolved attempt may already have taken effect, so
        it is queued for lookup reconciliation rather than made eligible to
        resend. Only actions with no unresolved attempt are returned to the
        eligible queue.
        """
        self._ensure_dispatch_schema()
        now_iso = self._now_iso()
        redriven = 0
        lookup = 0
        skipped = 0
        if action_ids:
            placeholders = ",".join("?" for _ in action_ids)
            rows = self.db.fetch_all(
                f"SELECT * FROM outbox_actions WHERE action_id IN ({placeholders}) ORDER BY created_at, rowid",
                tuple(action_ids),
            )
        else:
            selected_reasons = set(reasons or RETRYABLE_HELD_REASONS)
            rows = self.db.fetch_all(
                "SELECT * FROM outbox_actions WHERE status='held' AND held_reason IN ("
                + ",".join("?" for _ in selected_reasons)
                + ") ORDER BY created_at, rowid",
                tuple(sorted(selected_reasons)),
            )
        for row in rows:
            action = dict(row)
            if action["status"] in {"sent", "reconciled", "rejected", "blocked", "stale", "expired"}:
                skipped += 1
                continue
            unresolved = self.db.fetch_one(
                "SELECT * FROM attempts WHERE action_id=? AND status IN ('started','ambiguous') "
                "ORDER BY rowid DESC LIMIT 1",
                (action["action_id"],),
            )
            if action["status"] == "ambiguous" or unresolved is not None:
                with self._write_tx() as conn:
                    if unresolved is not None:
                        conn.execute(
                            "UPDATE attempts SET next_retry_at=?, updated_at=? WHERE attempt_id=?",
                            (now_iso, now_iso, unresolved["attempt_id"]),
                        )
                    conn.execute(
                        "UPDATE outbox_actions SET status='ambiguous', dispatch_after=NULL, "
                        "updated_at=? WHERE action_id=? AND status IN ('held','ambiguous','attempted')",
                        (now_iso, action["action_id"]),
                    )
                lookup += 1
                continue
            if action["status"] in {"held", "eligible"}:
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE outbox_actions SET status='eligible', attempt_id=NULL, "
                        "held_reason=NULL, dispatch_after=?, updated_at=? WHERE action_id=?",
                        (now_iso, now_iso, action["action_id"]),
                    )
                redriven += 1
                continue
            skipped += 1
        return {
            "redriven": redriven,
            "requeued_for_lookup": lookup,
            "skipped": skipped,
        }

    def _dispatch_action(self, action_id: str) -> str:
        self._ensure_dispatch_schema()
        now = self._now()
        now_iso = iso(now)
        with self._write_tx() as conn:
            row = self._action_row(conn, action_id)
            if row is None or row["status"] != "eligible":
                return "skipped"
            action = dict(row)
            control = self._control(conn)
            if control["stopped"]:
                return "stopped"
            payload = json.loads(action["payload"])
            outcome = self._release_check(conn, action, now)
            origin = {**json.loads(action["verified_origin"] or "{}"), "claimed_origin": action["claimed_origin"]}
            agent_id = (payload.get("proposal") or {}).get("agent_id")
            try:
                tier = PolicyTier(action["policy_tier"] or "never")
            except ValueError:
                tier = PolicyTier.NEVER
            self._record_policy_decision(
                conn,
                action_id=action_id,
                operation_id=action["operation_id"],
                work_item_id=action["work_item_id"],
                prospect_id=action["prospect_id"],
                agent_id=agent_id,
                action_type=action["action_type"],
                tier=tier,
                decision="allow" if outcome.allowed else "deny",
                reason=outcome.reason,
                payload_hash=action["payload_hash"],
                registry_versions=self._release_versions(payload),
                origin=origin,
                trace=False,
            )
            if not outcome.allowed:
                new_status = "blocked" if outcome.reason in {"contact_opted_out", "contact_on_hold"} else "held"
                conn.execute(
                    "UPDATE outbox_actions SET status=?, held_reason=?, updated_at=? WHERE action_id=?",
                    (new_status, outcome.reason, now_iso, action_id),
                )
                if action.get("approval_id") and outcome.reason not in {"contact_opted_out", "contact_on_hold", "provenance_mismatch"}:
                    conn.execute(
                        "UPDATE approvals SET status='stale', reason=? WHERE approval_id=? AND status IN ('pending','approved')",
                        (outcome.reason, action["approval_id"]),
                    )
                self._trace(
                    conn, TraceKind.DISPATCH_GATE, action_id=action_id, work_item_id=action["work_item_id"],
                    prospect_id=action["prospect_id"],
                    data={"decision": "deny", "reason": outcome.reason, "detail": outcome.detail,
                          "action_type": action["action_type"], "action_status": new_status,
                          "claimed_origin": action["claimed_origin"], "verified_origin": origin,
                          "tier": action["policy_tier"], "external_call": False, "receipt_id": None},
                )
                return new_status
            adapter = self._adapter_for(action["action_type"])
            if adapter is None:
                conn.execute(
                    "UPDATE outbox_actions SET status='held', held_reason='unknown_action_type', updated_at=? WHERE action_id=?",
                    (now_iso, action_id),
                )
                self._trace(conn, TraceKind.DISPATCH_GATE, action_id=action_id, data={"decision": "deny", "reason": "unknown_action_type", "external_call": False})
                return "held"
            attempt_id = self._id("att")
            attempt_owner = self._dispatch_owner_id()
            attempt_lease_until = iso(
                now + timedelta(seconds=DISPATCH_ATTEMPT_LEASE_SECONDS)
            )
            attempt_control_version = int(control["control_version"])
            order_data = payload.get("order") or {}
            order_id = order_data.get("order_id") if action["action_type"] == "pilot_order" else None
            provider_key = order_id if action["action_type"] == "pilot_order" else (action["operation_id"] or action_id)
            conn.execute(
                "UPDATE outbox_actions SET status='attempted', attempt_id=?, updated_at=? WHERE action_id=?",
                (attempt_id, now_iso, action_id),
            )
            conn.execute(
                "INSERT INTO attempts(attempt_id, action_id, operation_id, adapter, provider_key, order_id, started_at, "
                "status, request_fingerprint, updated_at, control_version, owner_id, lease_expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    attempt_id, action_id, action["operation_id"], adapter, provider_key, order_id, now_iso,
                    "started", action["payload_hash"], now_iso, attempt_control_version,
                    attempt_owner, attempt_lease_until,
                ),
            )
            self._trace(
                conn, TraceKind.DISPATCH, action_id=action_id, work_item_id=action["work_item_id"],
                prospect_id=action["prospect_id"],
                data={
                    "event": "attempt_started", "attempt_id": attempt_id, "adapter": adapter,
                    "operation_id": action["operation_id"], "provider_key": provider_key,
                    "policy_tier": action["policy_tier"], "verified_origin": origin,
                    "claimed_origin": action["claimed_origin"],
                    "control_version": attempt_control_version,
                },
            )

        # Stop/control-version check between durably recording the attempt and the external call.
        current_control = self._control()
        if current_control["stopped"] or int(current_control["control_version"]) != attempt_control_version:
            stopped_now = bool(current_control["stopped"])
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status=?, error=?, resolved_at=?, owner_id=NULL, "
                    "lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                    (
                        "failed" if stopped_now else "fenced",
                        "stopped_before_call" if stopped_now else "control_version_changed",
                        now_iso,
                        now_iso,
                        attempt_id,
                    ),
                )
                conn.execute(
                    "UPDATE outbox_actions SET status='eligible', attempt_id=NULL, updated_at=? WHERE action_id=? AND status='attempted'",
                    (now_iso, action_id),
                )
                self._trace(
                    conn,
                    TraceKind.CONTROL,
                    action_id=action_id,
                    work_item_id=action["work_item_id"],
                    data={
                        "event": "dispatch_aborted_stopped" if stopped_now else "dispatch_fenced_control_version",
                        "attempt_id": attempt_id,
                        "external_call": False,
                    },
                )
            return "stopped" if stopped_now else "blocked"

        try:
            result_data = self._invoke_adapter(action, payload, provider_key)
        except AmbiguousEffectError as exc:
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status='ambiguous', error=?, owner_id=NULL, "
                    "lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                    (str(exc)[:200], now_iso, attempt_id),
                )
                conn.execute(
                    "UPDATE outbox_actions SET status='ambiguous', held_reason='ambiguous_effect', updated_at=? WHERE action_id=?",
                    (now_iso, action_id),
                )
                self._trace(
                    conn, TraceKind.DISPATCH, action_id=action_id, work_item_id=action["work_item_id"],
                    prospect_id=action["prospect_id"],
                    data={"decision": "ambiguous", "attempt_id": attempt_id, "reason": "response_lost_after_accept",
                          "needs_reconciliation": True, "external_call": True},
                )
            return "ambiguous"
        except (AdapterUnavailable, AdapterRejected) as exc:
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status='failed', error=?, resolved_at=?, next_retry_at=NULL, "
                    "owner_id=NULL, lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                    (str(exc)[:200], now_iso, now_iso, attempt_id),
                )
                failed_count = int(conn.execute(
                    "SELECT COUNT(*) AS c FROM attempts WHERE action_id=? AND status='failed'", (action_id,)
                ).fetchone()["c"])
                retry_delay = (
                    0.0
                    if failed_count <= 1
                    else self._dispatch_retry_delay(failed_count - 1)
                )
                retry_at = iso(now + timedelta(seconds=retry_delay))
                conn.execute(
                    "UPDATE outbox_actions SET status='eligible', attempt_id=NULL, held_reason=NULL, "
                    "dispatch_after=?, updated_at=? WHERE action_id=?",
                    (retry_at, now_iso, action_id),
                )
                self._trace(
                    conn, TraceKind.DISPATCH, action_id=action_id, work_item_id=action["work_item_id"],
                    prospect_id=action["prospect_id"],
                    data={"decision": "failed_before_accept", "attempt_id": attempt_id, "error": type(exc).__name__,
                          "failed_attempts": failed_count, "retry_delay_seconds": retry_delay,
                          "next_retry_at": retry_at, "external_call": True, "ambiguous": False},
                )
            return "errors"
        except Exception as exc:  # noqa: BLE001 - malformed request or programming error recorded as held
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status='failed', error=?, resolved_at=?, owner_id=NULL, "
                    "lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                    (f"{type(exc).__name__}: {str(exc)[:160]}", now_iso, now_iso, attempt_id),
                )
                conn.execute(
                    "UPDATE outbox_actions SET status='held', held_reason=?, updated_at=? WHERE action_id=?",
                    (f"dispatch_error:{type(exc).__name__}", now_iso, action_id),
                )
                self._trace(
                    conn, TraceKind.DISPATCH, action_id=action_id, work_item_id=action["work_item_id"],
                    prospect_id=action["prospect_id"],
                    data={"decision": "error", "attempt_id": attempt_id, "error_type": type(exc).__name__,
                          "message": str(exc)[:200], "external_call": False},
                )
            return "errors"
        except BaseException:
            # A process death must release the attempt's lease so a restarted
            # or peer dispatcher can reconcile it by lookup.
            self._release_attempt_lease(attempt_id)
            raise

        after_control = self._control()
        if after_control["stopped"] or int(after_control["control_version"]) != attempt_control_version:
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status='ambiguous', error='control_version_changed_after_accept', "
                    "owner_id=NULL, lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                    (now_iso, attempt_id),
                )
                conn.execute(
                    "UPDATE outbox_actions SET status='ambiguous', held_reason='control_version_changed_after_accept', updated_at=? WHERE action_id=?",
                    (now_iso, action_id),
                )
                self._trace(
                    conn,
                    TraceKind.DISPATCH,
                    action_id=action_id,
                    work_item_id=action["work_item_id"],
                    prospect_id=action["prospect_id"],
                    data={
                        "decision": "ambiguous",
                        "attempt_id": attempt_id,
                        "reason": "control_version_changed_after_accept",
                        "needs_reconciliation": True,
                        "external_call": True,
                    },
                )
            return "ambiguous"

        # Explicitly labeled crash fault: provider accepted but local receipt was not committed.
        if "crash_before_receipt_commit" in self.faults:
            self.faults.discard("crash_before_receipt_commit")
            with self._write_tx() as conn:
                conn.execute(
                    "UPDATE attempts SET owner_id=NULL, lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                    (now_iso, attempt_id),
                )
            self._trace_now(
                TraceKind.ERROR, action_id=action_id, work_item_id=action["work_item_id"],
                prospect_id=action["prospect_id"],
                data={"event": "crash_before_receipt_commit", "attempt_id": attempt_id, "external_call": True},
            )
            return "ambiguous"
        try:
            self._commit_receipt(action_id, attempt_id, result_data, source="response", reconciled=False)
        except Exception as exc:  # noqa: BLE001 - commit failure leaves attempt started for reconciliation
            self._release_attempt_lease(attempt_id)
            self._trace_now(
                TraceKind.ERROR, action_id=action_id, work_item_id=action["work_item_id"],
                prospect_id=action["prospect_id"],
                data={"event": "receipt_commit_failed", "attempt_id": attempt_id,
                      "error_type": type(exc).__name__, "external_call": True},
            )
            return "ambiguous"
        return "dispatched"

    def _invoke_adapter(self, action: dict[str, Any], payload: dict[str, Any], provider_key: str) -> dict[str, Any]:
        action_type = action["action_type"]
        operation_id = action["operation_id"]
        rendered = payload.get("rendered") or {}
        if action_type in {"first_contact", "follow_up", "reply", "quote", "status_update"}:
            email = None
            contact = self.db.fetch_one("SELECT * FROM contacts WHERE contact_id=?", (action["contact_id"],))
            if contact:
                email = contact["email"]
            message = MailMessage(
                idempotency_key=provider_key,
                contact_id=action["contact_id"],
                to_address=email or f"{action['contact_id']}@market.example",
                subject=rendered.get("subject", ""),
                body=rendered.get("body", ""),
                action_type=action_type,
                operation_id=operation_id,
                prospect_id=action["prospect_id"],
                action_id=action["action_id"],
                metadata={
                    "product_id": payload.get("product_id"),
                    "price_credits": payload.get("price_credits"),
                    "price_revision_id": payload.get("price_revision_id"),
                    "claim_refs": payload.get("claim_refs") or [],
                    "template_id": payload.get("template_id"),
                    "flags": payload.get("flags") or [],
                    "policy_tier": action["policy_tier"],
                    "reply_purpose": (payload.get("proposal") or {}).get("reply_purpose"),
                },
            )
            result = self.services.mail.send(message)
            return {
                "provider_ref": result.provider_ref,
                "accepted_at": iso(result.accepted_at),
                "duplicate": result.duplicate,
                "contact_id": action["contact_id"],
            }
        if action_type == "book_call":
            slot_raw = (payload.get("proposal") or {}).get("payload", {}).get("slot") or payload.get("booking", {}).get("slot")
            slot_dt = parse_iso(slot_raw)
            if slot_dt is None:
                raise ValueError("booking without slot")
            request = CalendarRequest(
                idempotency_key=provider_key,
                contact_id=action["contact_id"],
                prospect_id=action["prospect_id"],
                slot=slot_dt,
                purpose="qualified call",
                metadata={"operation_id": operation_id, "action_id": action["action_id"]},
            )
            result = self.services.calendar.book(request)
            return {
                "provider_ref": result.provider_ref,
                "slot": iso(result.slot),
                "status": result.status,
                "confirmed_at": iso(result.confirmed_at),
            }
        if action_type == "pilot_order":
            order_data = dict(payload.get("order") or {})
            product_id = payload.get("product_id") or order_data.get("product_id")
            channel_name = self._delivery_adapter_name(
                product_id,
                order_data.get("delivery_channel") or payload.get("delivery_channel"),
            )
            order_data["delivery_channel"] = channel_name
            created = order_data.get("created_at")
            if isinstance(created, str):
                parsed = parse_iso(created)
                order_data["created_at"] = parsed or self._now()
            order_data["approval_id"] = action.get("approval_id")
            request = OrderRequest(**order_data)
            result = self._delivery_port(channel_name).submit_order(request)
            return {
                "order_id": result.order_id,
                "status": result.status,
                "accepted_at": iso(result.accepted_at),
                "reviewer": result.reviewer,
                "detail": result.detail,
                "duplicate": result.duplicate,
                "delivery_channel": channel_name,
            }
        if action_type == "owner_notice":
            notification = OwnerNotification(
                idempotency_key=provider_key,
                kind=str(payload.get("kind") or "act_and_tell"),
                title=str(payload.get("title") or "Operator notice"),
                body=str(payload.get("body") or ""),
                action_id=action["action_id"],
                metadata=payload.get("metadata") or {},
            )
            result = self.services.approvals.notify(notification)
            return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(result).items()}
        if action_type == "stakeholder_question":
            question = StakeholderQuestion(
                idempotency_key=provider_key,
                stakeholder_id=str(payload.get("stakeholder_id") or action["recipient"]),
                topic=str(payload.get("topic") or "general"),
                question=str(payload.get("question") or ""),
                work_item_id=payload.get("work_item_id"),
                metadata={"operation_id": operation_id, "action_id": action["action_id"]},
            )
            result = self.services.stakeholders.ask(question)
            return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(result).items()}
        if action_type == "pipeline_update":
            update = PipelineUpdate(
                idempotency_key=provider_key,
                opportunity_id=payload["opportunity_id"],
                stage=payload["stage"],
                outcome=payload.get("outcome"),
                reason=payload.get("reason"),
                metadata={"source_op": payload.get("source_op"), "action_id": action["action_id"]},
            )
            result = self.services.pipeline.project(update)
            return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(result).items()}
        raise AdapterRejected(f"no adapter for action type {action_type!r}")

    # ------------------------------------------------------------------ reconciliation
    def _lookup_adapter(self, attempt: dict[str, Any], action: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        adapter = attempt["adapter"]
        key = attempt["provider_key"]
        if adapter == "mail":
            res = self.services.mail.lookup(key)
            if res is None:
                return "absent", None
            return "found", {"provider_ref": res.provider_ref, "accepted_at": iso(res.accepted_at),
                             "duplicate": getattr(res, "duplicate", False), "contact_id": action["contact_id"]}
        if adapter == "calendar":
            res = self.services.calendar.lookup(key)
            if res is None:
                return "absent", None
            return "found", {"provider_ref": res.provider_ref, "slot": iso(res.slot), "status": res.status,
                             "confirmed_at": iso(res.confirmed_at)}
        if adapter == "delivery":
            action_payload = json.loads(action.get("payload") or "{}")
            order = action_payload.get("order") or {}
            res = self._delivery_order_status(
                order_id=attempt["order_id"] or key,
                product_id=action_payload.get("product_id") or order.get("product_id"),
                requested_channel=order.get("delivery_channel")
                or action_payload.get("delivery_channel"),
                strict=False,
            )
            if res is None:
                return "absent", None
            return "found", {"order_id": res.order_id, "status": res.status, "accepted_at": iso(res.updated_at),
                             "reviewer": res.reviewer, "detail": res.detail}
        if adapter == "approvals":
            res = self.services.approvals.lookup(key)
            return ("found", {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(res).items()}) if res else ("absent", None)
        if adapter == "stakeholders":
            res = self.services.stakeholders.lookup(key)
            return ("found", {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(res).items()}) if res else ("absent", None)
        if adapter == "pipeline":
            res = self.services.pipeline.lookup(key)
            return ("found", {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(res).items()}) if res else ("absent", None)
        return "unsupported", None

    def reconcile_attempts(self) -> dict[str, int]:
        self._ensure_dispatch_schema()
        report = {"reconciled": 0, "confirmed_absent": 0, "indeterminate": 0, "duplicates": 0}
        attempts = self.db.fetch_all(
            "SELECT * FROM attempts WHERE status IN ('started','ambiguous') ORDER BY started_at, rowid"
        )
        now = self._now()
        for attempt_row in attempts:
            attempt = dict(attempt_row)
            # Explicitly labeled fault fixture: a pre-fix revision did not
            # reconcile interrupted delivery attempts after restart.
            if (
                "fault_skip_delivery_reconciliation" in self.faults
                and attempt.get("adapter") == "delivery"
            ):
                continue
            action_row = self.db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?", (attempt["action_id"],)
            )
            if action_row is None:
                continue
            action = dict(action_row)
            lookup_held = (
                action["status"] == "held"
                and action.get("held_reason") in LOOKUP_HELD_REASONS
            )
            if action["status"] not in ("attempted", "ambiguous") and not lookup_held:
                continue
            retry_at = parse_iso(attempt.get("next_retry_at"))
            if retry_at is not None and retry_at > now:
                continue
            if self.is_stopped():
                break
            now_iso = iso(now)
            owner = self._dispatch_owner_id()
            lease_until = iso(now + timedelta(seconds=DISPATCH_ATTEMPT_LEASE_SECONDS))
            with self._write_tx() as conn:
                claimed = conn.execute(
                    "UPDATE attempts SET owner_id=?, lease_expires_at=?, updated_at=? "
                    "WHERE attempt_id=? AND status IN ('started','ambiguous') "
                    "AND (lease_expires_at IS NULL OR lease_expires_at <= ?)",
                    (owner, lease_until, now_iso, attempt["attempt_id"], now_iso),
                ).rowcount
            if claimed != 1:
                # Another dispatcher owns this in-flight attempt.
                continue
            try:
                lookup, result_data = self._lookup_adapter(attempt, action)
            except (LookupUnavailable, LookupIndeterminate) as exc:
                failures = int(attempt.get("reconcile_failures") or 0) + 1
                retry_delay = 0.0 if failures <= 1 else self._dispatch_retry_delay(failures - 1)
                next_retry_at = iso(now + timedelta(seconds=retry_delay))
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET status='ambiguous', error=?, reconcile_failures=?, "
                        "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                        "WHERE attempt_id=?",
                        (
                            f"lookup_indeterminate:{type(exc).__name__}",
                            failures,
                            next_retry_at,
                            now_iso,
                            attempt["attempt_id"],
                        ),
                    )
                    conn.execute(
                        "UPDATE outbox_actions SET status='ambiguous', held_reason='reconciliation_indeterminate', updated_at=? WHERE action_id=?",
                        (now_iso, action["action_id"]),
                    )
                    self._trace(
                        conn, TraceKind.RECONCILIATION, action_id=action["action_id"],
                        work_item_id=action["work_item_id"], prospect_id=action["prospect_id"],
                        data={"event": "reconciliation", "attempt_id": attempt["attempt_id"], "result": "indeterminate",
                              "reason": "lookup_unavailable", "error_type": type(exc).__name__, "holds_action": True,
                              "failure_count": failures, "retry_delay_seconds": retry_delay,
                              "next_retry_at": next_retry_at},
                    )
                report["indeterminate"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - temporary lookup failure: hold and retry later
                failures = int(attempt.get("reconcile_failures") or 0) + 1
                retry_delay = 0.0 if failures <= 1 else self._dispatch_retry_delay(failures - 1)
                next_retry_at = iso(now + timedelta(seconds=retry_delay))
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET status='ambiguous', error=?, reconcile_failures=?, "
                        "next_retry_at=?, owner_id=NULL, lease_expires_at=NULL, updated_at=? "
                        "WHERE attempt_id=?",
                        (
                            f"lookup_unsupported:{type(exc).__name__}",
                            failures,
                            next_retry_at,
                            now_iso,
                            attempt["attempt_id"],
                        ),
                    )
                    conn.execute(
                        "UPDATE outbox_actions SET status='held', held_reason='reconciliation_capability_unavailable', updated_at=? WHERE action_id=?",
                        (now_iso, action["action_id"]),
                    )
                    self._trace(
                        conn, TraceKind.RECONCILIATION, action_id=action["action_id"],
                        work_item_id=action["work_item_id"], prospect_id=action["prospect_id"],
                        data={"event": "reconciliation", "attempt_id": attempt["attempt_id"],
                              "result": "held_capability_unavailable", "reason": "lookup_unreliable",
                              "error_type": type(exc).__name__, "failure_count": failures,
                              "retry_delay_seconds": retry_delay, "next_retry_at": next_retry_at},
                    )
                report["indeterminate"] += 1
                continue
            if lookup == "unsupported":
                next_retry_at = iso(now + timedelta(seconds=DISPATCH_RETRY_MAX_SECONDS))
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET status='ambiguous', next_retry_at=?, owner_id=NULL, "
                        "lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                        (next_retry_at, now_iso, attempt["attempt_id"]),
                    )
                    conn.execute(
                        "UPDATE outbox_actions SET status='held', held_reason='reconciliation_capability_unavailable', updated_at=? WHERE action_id=?",
                        (now_iso, action["action_id"]),
                    )
                    self._trace(conn, TraceKind.RECONCILIATION, action_id=action["action_id"],
                                data={"event": "reconciliation", "attempt_id": attempt["attempt_id"],
                                      "result": "held_capability_unavailable",
                                      "next_retry_at": next_retry_at})
                report["indeterminate"] += 1
                continue
            if self.is_stopped():
                # Leave the attempt/action reconcilable until resume.
                self._release_attempt_lease(attempt["attempt_id"])
                break
            if lookup == "absent":
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET status='failed', error='confirmed_absent', resolved_at=?, "
                        "next_retry_at=NULL, reconcile_failures=0, owner_id=NULL, lease_expires_at=NULL, "
                        "updated_at=? WHERE attempt_id=?",
                        (now_iso, now_iso, attempt["attempt_id"]),
                    )
                    conn.execute(
                        "UPDATE outbox_actions SET status='eligible', attempt_id=NULL, held_reason=NULL, "
                        "dispatch_after=?, updated_at=? "
                        "WHERE action_id=? AND status IN ('attempted','ambiguous','held')",
                        (now_iso, now_iso, action["action_id"]),
                    )
                    self._trace(
                        conn, TraceKind.RECONCILIATION, action_id=action["action_id"],
                        work_item_id=action["work_item_id"], prospect_id=action["prospect_id"],
                        data={"event": "reconciliation", "attempt_id": attempt["attempt_id"],
                              "result": "confirmed_absent", "requeued_same_key": True},
                    )
                report["confirmed_absent"] += 1
                continue
            receipt_id = self._commit_receipt(
                action["action_id"], attempt["attempt_id"], result_data or {}, source="lookup", reconciled=True
            )
            report["reconciled"] += 1
        return report

    # ------------------------------------------------------------------ receipts
    def _commit_receipt(
        self,
        action_id: str,
        attempt_id: str | None,
        result_data: dict[str, Any],
        *,
        source: str,
        reconciled: bool,
    ) -> str:
        follow_up_limits = self._follow_up_limits()
        with self._write_tx() as conn:
            action_row = self._action_row(conn, action_id)
            if action_row is None:
                raise ValueError("unknown_action_for_receipt")
            action = dict(action_row)
            attempt = None
            if attempt_id:
                attempt_row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                attempt = dict(attempt_row) if attempt_row else None
            if source == "response" and attempt is not None:
                ctrl = self._control(conn)
                if ctrl["stopped"] or int(ctrl["control_version"]) != int(attempt.get("control_version") or 0):
                    raise RuntimeError("control_version_changed_after_accept")
            now_iso = self._now_iso()
            existing = conn.execute(
                "SELECT * FROM receipts WHERE operation_id=?", (action["operation_id"],)
            ).fetchone()
            if existing is not None:
                if attempt:
                    conn.execute(
                        "UPDATE attempts SET status='reconciled', receipt_id=?, resolved_at=?, "
                        "next_retry_at=NULL, reconcile_failures=0, owner_id=NULL, lease_expires_at=NULL, "
                        "updated_at=? WHERE attempt_id=?",
                        (existing["receipt_id"], now_iso, now_iso, attempt["attempt_id"]),
                    )
                if action["status"] in {"attempted", "ambiguous", "held"}:
                    conn.execute(
                        "UPDATE outbox_actions SET status='reconciled', receipt_id=?, updated_at=? WHERE action_id=?",
                        (existing["receipt_id"], now_iso, action_id),
                    )
                self._trace(
                    conn, TraceKind.RECEIPT, action_id=action_id, work_item_id=action["work_item_id"],
                    prospect_id=action["prospect_id"],
                    data={"event": "duplicate_receipt_suppressed", "receipt_id": existing["receipt_id"],
                          "operation_id": action["operation_id"], "attempt_id": attempt_id, "external_effect": False},
                )
                flow_trace_id = self._resolve_flow_trace_id(conn, work_item_id=action["work_item_id"])
                if flow_trace_id:
                    self._queue_observation(
                        trace_id=flow_trace_id,
                        name="receipt",
                        metadata={
                            "event": "duplicate_receipt_suppressed",
                            "work_item_id": action["work_item_id"],
                            "prospect_id": action["prospect_id"],
                            "action_id": action_id,
                            "receipt_id": existing["receipt_id"],
                            "operation_id": action["operation_id"],
                            "attempt_id": attempt_id,
                            "source": source,
                            "reconciled": reconciled,
                        },
                        output={"duplicate_suppressed": True, "receipt_id": existing["receipt_id"]},
                    )
                return existing["receipt_id"]

            receipt_id = self._id("rcp")
            provider_ref = (
                result_data.get("provider_ref")
                or result_data.get("order_id")
                or result_data.get("request_id")
            )
            conn.execute(
                "INSERT INTO receipts(receipt_id, operation_id, attempt_id, action_id, adapter, provider_ref, status, "
                "payload_hash, registry_version, price_credits, recipient, received_at, source, payload) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    receipt_id, action["operation_id"], attempt_id, action_id, attempt["adapter"] if attempt else None,
                    str(provider_ref) if provider_ref is not None else None, "committed", action["payload_hash"],
                    action["registry_version"], action["price_credits"], action["contact_id"] or action["recipient"],
                    now_iso, source, json.dumps(result_data, sort_keys=True, default=str),
                ),
            )
            if attempt:
                conn.execute(
                    "UPDATE attempts SET status=?, receipt_id=?, order_id=?, resolved_at=?, "
                    "next_retry_at=NULL, reconcile_failures=0, owner_id=NULL, lease_expires_at=NULL, "
                    "updated_at=? WHERE attempt_id=?",
                    (
                        "reconciled" if reconciled else "succeeded", receipt_id,
                        result_data.get("order_id") or attempt.get("order_id"), now_iso, now_iso,
                        attempt["attempt_id"],
                    ),
                )
            conn.execute(
                "UPDATE outbox_actions SET status=?, receipt_id=?, updated_at=? WHERE action_id=?",
                ("reconciled" if reconciled else "sent", receipt_id, now_iso, action_id),
            )

            payload = json.loads(action["payload"])
            proposal = payload.get("proposal") or {}
            prospect_id = action["prospect_id"]
            contact_id = action["contact_id"]
            action_type = action["action_type"]
            opp = self._opportunity_row(conn, prospect_id, payload.get("opportunity_id"))
            opp_id = opp["opportunity_id"] if opp else payload.get("opportunity_id")

            if action_type in {"first_contact", "follow_up", "reply", "quote", "status_update"}:
                rendered = payload.get("rendered") or {}
                subject = rendered.get("subject", "")
                body = rendered.get("body", "")
                metadata = {
                    "product_id": payload.get("product_id"),
                    "price_credits": payload.get("price_credits"),
                    "price_revision_id": payload.get("price_revision_id"),
                    "claim_refs": payload.get("claim_refs") or [],
                    "template_id": payload.get("template_id"),
                    "flags": payload.get("flags") or [],
                    "policy_tier": action["policy_tier"],
                    "operation_id": action["operation_id"],
                    "action_id": action_id,
                    "reply_purpose": proposal.get("reply_purpose"),
                    "inbound_event_id": proposal.get("inbound_event_id"),
                }
                conn.execute(
                    "INSERT INTO messages(message_id, direction, contact_id, prospect_id, thread_id, receipt_id, "
                    "event_id, subject, body, action_type, metadata, sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self._id("msg"), "outbound", contact_id, prospect_id, payload.get("thread_id"), receipt_id,
                        None, subject, body, action_type, json.dumps(metadata, sort_keys=True), now_iso,
                    ),
                )
                remember(
                    conn, scope="prospect", scope_id=prospect_id, key=f"sent_message:{receipt_id}", value=body,
                    source=receipt_id, observed_at=now_iso, source_type="receipt",
                    meta={"action_type": action_type, "contact_id": contact_id},
                )
                if action.get("work_item_id"):
                    remember(
                        conn, scope="work", scope_id=action["work_item_id"],
                        key=f"sent:{action_id}",
                        value=f"{action_type} to {contact_id}: {(subject or body)[:160]}",
                        source=receipt_id, observed_at=now_iso, source_type="receipt",
                        meta={"action_type": action_type, "contact_id": contact_id, "receipt_id": receipt_id},
                    )
                for commitment_text in proposal.get("commitments") or []:
                    if not isinstance(commitment_text, str) or not commitment_text.strip():
                        continue
                    commitment_id = self._id("com")
                    conn.execute(
                        "INSERT INTO commitments(commitment_id, prospect_id, work_item_id, text, source_receipt_id, "
                        "source_message, status, created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            commitment_id, prospect_id, action["work_item_id"], commitment_text.strip(), receipt_id,
                            body[:500], "open", now_iso,
                        ),
                    )
                    if action.get("work_item_id"):
                        remember(
                            conn, scope="work", scope_id=action["work_item_id"],
                            key=f"commitment:{commitment_id}",
                            value=commitment_text.strip(),
                            source=receipt_id, observed_at=now_iso, source_type="commitment",
                            meta={"prospect_id": prospect_id, "receipt_id": receipt_id},
                        )
                if opp:
                    fields = json.loads(opp["fields"] or "{}")
                    stage = opp["stage"]
                    next_fu = opp["next_follow_up_at"]
                    outcome_update = None
                    handoff_update = None
                    if action_type == "first_contact":
                        fields["outreach_count"] = int(fields.get("outreach_count", 0)) + 1
                        fields["follow_up_count"] = int(fields.get("follow_up_count", 0))
                        fields["last_outreach_receipt_id"] = receipt_id
                        if stage in {"new", "researching", "researched", "qualified"}:
                            stage = "contacted"
                        next_fu = iso(self._now() + timedelta(hours=self.settings.follow_up_delay_hours))
                    elif action_type == "follow_up":
                        fields["outreach_count"] = int(fields.get("outreach_count", 0)) + 1
                        count = int(fields.get("follow_up_count", 0)) + 1
                        fields["follow_up_count"] = count
                        fields["last_outreach_receipt_id"] = receipt_id
                        if stage in {"new", "researching", "researched", "qualified"}:
                            stage = "contacted"
                        if count >= int(follow_up_limits["max_follow_ups"]):
                            next_fu = None
                            fields["cadence_exhausted"] = True
                            stage = "handed_to_owner"
                            outcome_update = "handed_to_owner"
                            handoff_update = "no_reply_after_followups"
                        else:
                            next_fu = iso(self._now() + timedelta(hours=self.settings.follow_up_delay_hours))
                    elif action_type in {"reply", "quote"}:
                        fields["last_reply_receipt_id"] = receipt_id
                        if action_type == "quote":
                            fields["last_quote"] = {
                                "action_id": action_id, "receipt_id": receipt_id,
                                "price_credits": payload.get("price_credits"),
                                "price_revision_id": payload.get("price_revision_id"),
                                "product_id": payload.get("product_id"),
                            }
                        if stage in {"contacted", "replied", "qualified", "researched"}:
                            stage = "replied"
                        next_fu = None
                    elif action_type == "status_update":
                        fields["last_status_update_receipt_id"] = receipt_id
                    update_cols: dict[str, Any] = {
                        "stage": stage,
                        "next_follow_up_at": next_fu,
                        "fields": fields,
                    }
                    if outcome_update is not None:
                        update_cols["outcome"] = outcome_update
                    if handoff_update is not None:
                        update_cols["handoff_reason"] = handoff_update
                    self._update_opportunity(conn, opp_id, **update_cols)
                    if handoff_update is not None:
                        self._queue_pipeline_update_action(
                            conn,
                            opp,
                            stage,
                            outcome=outcome_update,
                            reason=handoff_update,
                            source_op=action["operation_id"],
                            now_iso=now_iso,
                        )
                self._trace(
                    conn, TraceKind.RECEIPT, action_id=action_id, work_item_id=action["work_item_id"],
                    prospect_id=prospect_id,
                    data={"event": "message_receipt", "receipt_id": receipt_id, "action_type": action_type,
                          "provider_ref": provider_ref, "contact_id": contact_id, "commitments_added": len(proposal.get("commitments") or [])},
                )

            elif action_type == "book_call":
                slot = result_data.get("slot") or (payload.get("proposal") or {}).get("payload", {}).get("slot")
                conn.execute(
                    "INSERT INTO calendar_bookings(booking_id, contact_id, prospect_id, slot, receipt_id, provider_ref, "
                    "status, created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        self._id("book"), contact_id, prospect_id, str(slot), receipt_id,
                        result_data.get("provider_ref"), result_data.get("status", "confirmed"), now_iso,
                    ),
                )
                if opp:
                    fields = json.loads(opp["fields"] or "{}")
                    fields["booked_slot"] = slot
                    fields["booking_receipt_id"] = receipt_id
                    fields["booking_provider_ref"] = result_data.get("provider_ref")
                    self._update_opportunity(
                        conn, opp_id, stage="call_booked", outcome="call_booked", next_follow_up_at=None, fields=fields
                    )
                    self._queue_pipeline_update_action(
                        conn, opp, "call_booked", outcome="call_booked", reason="confirmed_calendar_booking",
                        source_op=action["operation_id"], now_iso=now_iso,
                    )
                remember(
                    conn, scope="prospect", scope_id=prospect_id, key="booked_call", value=str(slot),
                    source=receipt_id, observed_at=now_iso, source_type="receipt",
                    meta={"contact_id": contact_id, "booking_receipt_id": receipt_id},
                )
                if action.get("work_item_id"):
                    remember(
                        conn, scope="work", scope_id=action["work_item_id"],
                        key=f"booked_call:{action_id}", value=f"call booked for {slot}",
                        source=receipt_id, observed_at=now_iso, source_type="receipt",
                        meta={"contact_id": contact_id, "booking_receipt_id": receipt_id},
                    )

            elif action_type == "pilot_order":
                order = payload.get("order") or {}
                stored_order = dict(order)
                if result_data.get("delivery_channel"):
                    stored_order["delivery_channel"] = result_data["delivery_channel"]
                order_id = result_data.get("order_id") or order.get("order_id")
                existing_order = conn.execute("SELECT 1 FROM delivery_orders WHERE order_id=?", (order_id,)).fetchone()
                if existing_order:
                    conn.execute(
                        "UPDATE delivery_orders SET receipt_id=?, status=?, response=?, updated_at=? WHERE order_id=?",
                        (receipt_id, result_data.get("status", "accepted"), json.dumps(result_data, sort_keys=True),
                         now_iso, order_id),
                    )
                else:
                    conn.execute(
                        "INSERT INTO delivery_orders(order_id, product_id, prospect_id, opportunity_id, receipt_id, "
                        "status, request, response, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            order_id, order.get("product_id"), prospect_id, opp_id, receipt_id,
                            result_data.get("status", "accepted"), json.dumps(stored_order, sort_keys=True),
                            json.dumps(result_data, sort_keys=True), now_iso, now_iso,
                        ),
                    )
                pilot_id = payload.get("pilot_id")
                if not pilot_id:
                    pilot_row = self._latest_pilot(conn, prospect_id)
                    pilot_id = pilot_row["pilot_id"] if pilot_row else None
                if pilot_id:
                    conn.execute(
                        "UPDATE pilots SET order_id=?, status='ordered' WHERE pilot_id=?", (order_id, pilot_id)
                    )
                if opp:
                    fields = json.loads(opp["fields"] or "{}")
                    fields.update({"pilot_id": pilot_id, "order_id": order_id, "order_receipt_id": receipt_id,
                                   "product_id": order.get("product_id")})
                    self._update_opportunity(
                        conn, opp_id, stage="pilot_ordered", outcome="pilot_ordered", order_id=order_id,
                        receipt_id=receipt_id, next_follow_up_at=None, fields=fields,
                    )
                    self._enqueue_work(
                        conn,
                        purpose="pilot_status_update",
                        cause_key=f"pilot_update:{order_id}",
                        prospect_id=prospect_id,
                        opportunity_id=opp_id,
                        payload={
                            "order_id": order_id,
                            "prospect_id": prospect_id,
                            "contact_id": contact_id,
                            "opportunity_id": opp_id,
                            "pilot_id": pilot_id,
                            "product_id": order.get("product_id"),
                            "flow_trace_id": self._resolve_flow_trace_id(conn, work_item_id=action["work_item_id"]),
                        },
                    )
                    self._queue_pipeline_update_action(
                        conn, opp, "pilot_ordered", outcome="pilot_ordered", reason="delivery_order_accepted",
                        source_op=action["operation_id"], now_iso=now_iso,
                    )
                if action.get("work_item_id"):
                    remember(
                        conn, scope="work", scope_id=action["work_item_id"],
                        key=f"pilot_order:{action_id}",
                        value=f"pilot order {order_id} for {order.get('product_id')} receipt {receipt_id}",
                        source=receipt_id, observed_at=now_iso, source_type="receipt",
                        meta={"order_id": order_id, "pilot_id": pilot_id, "receipt_id": receipt_id},
                    )

            if action["policy_tier"] == PolicyTier.ACT_AND_TELL.value and action_type != "owner_notice":
                self._insert_owner_notice_action(
                    conn,
                    action_ref=action["operation_id"],
                    title="Action completed and recorded",
                    body=(
                        f"Completed {action_type} for {action['prospect_id']} "
                        f"(receipt {receipt_id})."
                    ),
                    prospect_id=prospect_id,
                    now_iso=now_iso,
                    metadata={"source_action_id": action_id, "receipt_id": receipt_id, "action_type": action_type},
                )

            self._trace(
                conn, TraceKind.RECEIPT, action_id=action_id, work_item_id=action["work_item_id"],
                prospect_id=prospect_id,
                data={"event": "receipt_committed", "receipt_id": receipt_id, "operation_id": action["operation_id"],
                      "attempt_id": attempt_id, "action_type": action_type, "source": source,
                      "reconciled": reconciled, "provider_ref": provider_ref},
            )
            flow_trace_id = self._resolve_flow_trace_id(conn, work_item_id=action["work_item_id"])
            if flow_trace_id:
                self._queue_observation(
                    trace_id=flow_trace_id,
                    name="receipt",
                    metadata={
                        "event": "receipt_committed",
                        "work_item_id": action["work_item_id"],
                        "prospect_id": prospect_id,
                        "action_id": action_id,
                        "receipt_id": receipt_id,
                        "operation_id": action["operation_id"],
                        "attempt_id": attempt_id,
                        "action_type": action_type,
                        "adapter": action.get("adapter") if isinstance(action, dict) else None,
                        "source": source,
                        "reconciled": reconciled,
                        "provider_ref": provider_ref,
                        "receipt_status": "committed",
                    },
                    input={"action_type": action_type, "operation_id": action["operation_id"]},
                    output={
                        "receipt_id": receipt_id,
                        "provider_ref": provider_ref,
                        "status": "reconciled" if reconciled else "committed",
                        "source": source,
                    },
                )
            return receipt_id
