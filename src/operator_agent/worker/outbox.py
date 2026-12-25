"""Outbox mixin: durable outbox action and approval insertion helpers."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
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
from ..core.render import ClaimBlocked, payload_hash, render_message, validate_free_text_claims
from ..persistence.db import Database, iso, parse_iso


class OutboxMixin:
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
