"""Proposal commit mixin: typed proposal commit and policy decisions."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any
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
from ..core.memory_ops import active_facts, forget_in_transaction, new_id as mem_new_id, remember, scrub_files
from ..core.policy import GateInput, ReleaseInput, evaluate_gate, recheck_release
from ..core.render import ClaimBlocked, payload_hash, render_message, validate_free_text_claims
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

from .common import (
    opp_id_from_work,
)


class ProposalCommitMixin:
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
