"""Intake mixin: durable ingress, opt-outs, seeding and quarantine."""
from __future__ import annotations

import hashlib
import json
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
from ..core.auth import FakeAuthProvider, Principal, UnauthorizedError
from ..core.injection import detect_injection
from ..core.memory_ops import active_facts, forget_in_transaction, new_id as mem_new_id, remember, scrub_files
from ..persistence.db import Database, iso, parse_iso

from .common import (
    _is_ambiguous_opt_out,
    _is_explicit_opt_out,
)


class IntakeMixin:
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

    def _should_commit_opt_out_suppression(self) -> bool:
        """Test/eval seam; production always commits explicit opt-out suppression."""
        return True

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
                if self._should_commit_opt_out_suppression():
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
                if not self._should_commit_opt_out_suppression():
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
