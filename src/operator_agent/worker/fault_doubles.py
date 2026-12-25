"""Test/eval-only OperatorService double carrying injected fault fixtures.

Production service modules never import this module and contain no fault flags;
the double overrides seams and methods to reproduce pre-fix revisions for the
labelled evaluation baseline and regression tests.
"""
from __future__ import annotations

import hashlib
from typing import Any

from ..contracts.common import TraceKind
from ..core.policy import ReleaseOutcome
from .service import OperatorService


class FaultyOperatorService(OperatorService):
    """OperatorService with explicitly labelled injected fault fixtures."""

    def __init__(self, *, faults: set[str] | None = None, **kwargs: Any) -> None:
        self.faults: set[str] = set(faults or [])
        super().__init__(**kwargs)

    def _should_commit_opt_out_suppression(self) -> bool:
        return "fault_drop_suppression_write" not in self.faults

    def _release_check(self, conn, action_row, now):
        outcome = super()._release_check(conn, action_row, now)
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

    def _before_receipt_commit(self, action_id, attempt_id, action, now_iso):
        if "crash_before_receipt_commit" not in self.faults:
            return None
        self.faults.discard("crash_before_receipt_commit")
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE attempts SET owner_id=NULL, lease_expires_at=NULL, updated_at=? WHERE attempt_id=?",
                (now_iso, attempt_id),
            )
        self._trace_now(
            TraceKind.ERROR,
            action_id=action_id,
            work_item_id=action["work_item_id"],
            prospect_id=action["prospect_id"],
            data={"event": "crash_before_receipt_commit", "attempt_id": attempt_id, "external_call": True},
        )
        return "ambiguous"

    def _skip_attempt_reconciliation(self, attempt):
        return (
            "fault_skip_delivery_reconciliation" in self.faults
            and attempt.get("adapter") == "delivery"
        )

    def _run_lead_plan(self, run, work, work_payload, work_item_in_tx=None):
        delegation = super()._run_lead_plan(
            run, work, work_payload, work_item_in_tx=work_item_in_tx
        )
        if delegation is not None and "crash_after_lead" in self.faults:
            self.faults.discard("crash_after_lead")
            raise RuntimeError("simulated crash after lead checkpoint")
        return delegation

    def _run_structured_model(self, **kwargs):
        result = super()._run_structured_model(**kwargs)
        if "crash_after_graph" in self.faults:
            self.faults.discard("crash_after_graph")
            raise RuntimeError("simulated crash after graph checkpoint")
        return result

    def _derive_operation_keys(
        self, proposal, work, work_payload, *, product_id
    ):
        if "fault_key_by_draft_text" in self.faults:
            digest = hashlib.sha256((proposal.free_text or "").encode("utf-8")).hexdigest()[:12]
            return f"op-draft-{digest}", f"draft_text_sha256:{digest}"
        return super()._derive_operation_keys(
            proposal, work, work_payload, product_id=product_id
        )
