"""Eval cases for the four scenarios in the platform submission record.

Each case exercises the real Operator mechanism behind one submitted scenario:

* ``operator-dead-letter-outreach`` (S01) — a poison outreach work item missing
  ``quote_hash`` is quarantined in ``dead_letters`` while valid work proceeds;
  an authorizing owner ``redrive_dead_letter`` with the repair requeues the same
  work item and it is sent exactly once.
* ``operator-missed-opt-out`` (S02) — an explicit opt-out reply commits contact
  suppression before any model call, blocks a ready reply and cancels a queued
  follow-up; if that write is dropped the contact keeps receiving mail.
* ``operator-gate-bypass`` (S03) — scheduler automation that claims manual /
  owner provenance is denied at the gate (``provenance_mismatch`` /
  ``unverified_origin``) while internal owner notices still pass.
* ``operator-stale-price-quote`` (S04) — a list-price activation invalidates the
  cached terms and stale approved quote, a fresh quote uses the new revision and
  price, needs exact owner approval, and stale bindings stay held.

The module is self-contained and imports only APIs present in earlier commits so
the same cases can also be executed against an earlier commit's source tree for
real "before" results.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

from .adapters.fakes import FakeServices
from .config import Settings
from .contracts import InboundEvent, parse_owner_command
from .core.auth import UnauthorizedError
from .core.clock import DeterministicClock
from .model.scripted import ScriptedModel
from .persistence.db import Database
from .worker.service import CommandRejected, OperatorService

try:  # earlier commits (used for real before results) have no fault_doubles module
    from .worker.fault_doubles import FaultyOperatorService
except Exception:  # pragma: no cover - availability depends on the source tree
    FaultyOperatorService = None

EVALUATION_START = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- fast runtime
try:  # pragma: no cover - availability depends on the source tree (earlier commits)
    from .runtime.deep_agents_runtime import RuntimeResult as _RuntimeResult
except Exception:  # noqa: BLE001
    _RuntimeResult = None


class FastEvalRuntime:
    """Deterministic runtime adapter returning the earlier/current RuntimeResult.

    Every routing, context, policy, approval, outbox, receipt and trace decision
    stays in ``OperatorService``; only the graph invocation is replaced so the
    eval cases stay deterministic and network-free.
    """

    def __init__(self, model: Any) -> None:
        self.model = model
        self.checkpoint_path = "in-memory-eval-checkpoints.sqlite"
        self._sessions: list[dict[str, Any]] = []

    def sessions(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._sessions]

    def scrub_threads(self, work_item_ids=None, terms=None) -> int:
        return 0

    def thread_exists(self, thread_id: str) -> bool:
        return any(item.get("thread_id") == thread_id for item in self._sessions)

    def checkpoint_count(self, thread_id: str | None = None) -> int:
        if thread_id is None:
            return len(self._sessions)
        return sum(1 for item in self._sessions if item.get("thread_id") == thread_id)

    def delete_thread(self, thread_id: str) -> None:
        self._sessions = [item for item in self._sessions if item.get("thread_id") != thread_id]

    def invoke(self, invocation: Any) -> Any:
        control_check = getattr(invocation, "control_check", None)
        if control_check is not None:
            control_check()
        response = self.model.invoke(invocation.model_task)
        if control_check is not None:
            control_check()
        work_item_id = str(invocation.work["work_item_id"])
        run_id = str(invocation.run["run_id"])
        agent_id = invocation.agent.agent_id
        top_level = bool(getattr(invocation, "top_level", True))
        thread_id = (
            f"work:{work_item_id}"
            if top_level
            else f"work:{work_item_id}:{agent_id}"
        )
        task_kind = str(getattr(invocation, "task_kind", ""))
        checkpoint_id = f"eval-cp:{work_item_id}:{task_kind}"
        trace_id = getattr(invocation, "flow_trace_id", None) or checkpoint_id
        output = response.output if isinstance(response.output, dict) else {
            "__non_object__": response.output
        }
        usage = response.usage
        usage_row = {
            "model": response.model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cost_usd": usage.cost_usd,
            "latency_ms": usage.latency_ms,
            "finish_reason": response.finish_reason,
        }
        session = {
            "work_item_id": work_item_id,
            "run_id": run_id,
            "agent_id": agent_id,
            "task_kind": task_kind,
            "thread_id": thread_id,
            "checkpoint_id": checkpoint_id,
            "graph_run_id": f"eval-run:{run_id}",
            "framework": "scripted-eval",
            "framework_entrypoint": "OperatorService._invoke_agent->ScriptedModel.invoke",
            "langfuse_trace_id": trace_id,
        }
        self._sessions.append(session)
        if _RuntimeResult is None:  # pragma: no cover
            return SimpleNamespace(
                output=output,
                text=response.text,
                model=response.model,
                usage=usage,
                model_calls=[usage_row],
                finish_reason=response.finish_reason,
                framework="scripted-eval",
                framework_entrypoint="OperatorService._invoke_agent->ScriptedModel.invoke",
                graph_runtime="in-process",
                graph_runnable="DirectInvocation",
                graph_name=f"eval-{agent_id}",
                graph_thread_id=thread_id,
                graph_checkpoint_id=checkpoint_id,
                graph_run_id=f"eval-run:{run_id}",
                graph_root_name=f"eval-{agent_id}",
                langfuse_trace_id=trace_id,
                langfuse_run_id=f"eval-run:{run_id}",
                latency_ms=usage.latency_ms,
                checkpoint_reused=False,
                tools_seen=[],
                tool_events=[],
            )
        return _RuntimeResult(
            output=output,
            text=response.text,
            model=response.model,
            usage=usage,
            model_calls=[usage_row],
            finish_reason=response.finish_reason,
            framework="scripted-eval",
            framework_entrypoint="OperatorService._invoke_agent->ScriptedModel.invoke",
            graph_runtime="in-process",
            graph_runnable="DirectInvocation",
            graph_name=f"eval-{agent_id}",
            graph_thread_id=thread_id,
            graph_checkpoint_id=checkpoint_id,
            graph_run_id=f"eval-run:{run_id}",
            graph_root_name=f"eval-{agent_id}",
            langfuse_trace_id=trace_id,
            langfuse_run_id=f"eval-run:{run_id}",
            latency_ms=usage.latency_ms,
        )


# --------------------------------------------------------------------------- harness helpers
def _faults_for(version: Any) -> set[str]:
    faults = getattr(version, "faults", None) or set()
    return set(faults)


@contextmanager
def _harness(
    work_dir: Path,
    version: Any,
    *,
    routing: str = "direct",
    settings_overrides: dict[str, Any] | None = None,
    extra_faults: set[str] | None = None,
) -> Iterator[SimpleNamespace]:
    work_dir = Path(work_dir)
    if work_dir.exists():
        import shutil

        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    settings_kwargs = {
        "db_path": work_dir / "operator.sqlite",
        "artifact_dir": work_dir / "artifacts",
        "owner_token": "synthetic-eval-owner-token",
        "source_token": "synthetic-eval-source-token",
        "stakeholder_token": "synthetic-eval-stakeholder-token",
        "langfuse_enabled": False,
    }
    try:
        settings = Settings(**settings_kwargs)
    except TypeError:
        settings_kwargs.pop("langfuse_enabled", None)
        settings = Settings(**settings_kwargs)
    if settings_overrides:
        from dataclasses import replace

        settings = replace(settings, **settings_overrides)
    settings.ensure_dirs()
    clock = DeterministicClock(EVALUATION_START)
    services = FakeServices(clock)
    model = ScriptedModel()
    db = Database(":memory:")
    db.migrate()
    faults_for_service = _faults_for(version) | set(extra_faults or set())
    service_kwargs = {
        "db": db,
        "services": services,
        "model": model,
        "settings": settings,
        "routing": routing,
        "auto_migrate": False,
    }
    if faults_for_service and FaultyOperatorService is not None:
        service = FaultyOperatorService(faults=faults_for_service, **service_kwargs)
    else:
        if faults_for_service:
            service_kwargs["faults"] = faults_for_service
        service = OperatorService(**service_kwargs)
    if hasattr(service, "agent_runtime"):
        fast_runtime = FastEvalRuntime(model)
        service.agent_runtime = fast_runtime
        service.runtime = fast_runtime
    _apply_eval_faults(service, set(faults_for_service))
    try:
        yield SimpleNamespace(
            service=service,
            db=db,
            clock=clock,
            services=services,
            model=model,
            settings=settings,
            path=settings.db_path,
        )
    finally:
        try:
            service.close()
        except Exception:
            pass
        try:
            db.close()
        except Exception:
            pass


def _apply_eval_faults(service: OperatorService, faults: set[str]) -> None:
    """Apply eval-harness-only injected faults for the labelled faulty baseline.

    These reproduce pre-fix behaviour without editing production modules; each
    fault is listed in the evaluation disclosure as an injected fixture.
    """
    if "eval_fault_redrive_noop" in faults and hasattr(service, "_cmd_redrive_dead_letter"):
        original = service._cmd_redrive_dead_letter

        def _redrive_noop(conn, principal, cmd):
            result = original(conn, principal, cmd)
            # Pre-fix behaviour: the redrive is acknowledged but the repaired
            # outreach item is not actually returned to the ready queue.
            conn.execute(
                "UPDATE work_items SET status='dead_letter', failure_cause='missing_quote_hash', "
                "updated_at=? WHERE work_item_id=?",
                (service._now_iso(), result.get("work_item_id")),
            )
            out = dict(result)
            out["requeued"] = False
            return out

        service._cmd_redrive_dead_letter = _redrive_noop


def _seed_prospect(
    service: OperatorService,
    *,
    prospect_id: str,
    contact_id: str,
    company: str,
) -> dict[str, Any]:
    prospect = {
        "prospect_id": prospect_id,
        "company": company,
        "primary_contact_id": contact_id,
        "need_type": "forge",
        "budget_credits": 1200,
        "builds": "a synthetic software release backlog",
        "need_summary": "one agreed backlog item blocking a release",
        "pilot_scope": "one agreed backlog item",
        "acceptance_reviewer": "Morgan Reviewer",
        "fixture_ref": "synthetic-fixture-v1",
    }
    contacts = [
        {
            "contact_id": contact_id,
            "name": f"{company} Contact",
            "role": "Engineering Lead",
            "email": f"{contact_id}@market.example",
            "consent": "unknown",
        }
    ]
    return service.add_prospect(prospect, contacts, enqueue=False)


def _event(
    service: OperatorService,
    external_event_id: str,
    event_type: str = "reply",
    *,
    event_id: str | None = None,
    text: str = "",
    prospect_id: str,
    contact_id: str,
    metadata: dict[str, Any] | None = None,
) -> InboundEvent:
    return InboundEvent(
        event_id=event_id or f"evt-{external_event_id}",
        source="local_market",
        external_event_id=external_event_id,
        type=event_type,
        received_at=service._now(),
        prospect_id=prospect_id,
        contact_id=contact_id,
        text=text,
        metadata={"product_id": "forge"} if metadata is None else metadata,
    )


def _ingest(service: OperatorService, event: InboundEvent) -> dict[str, Any]:
    return service.ingest_event(event, service.settings.source_token)


def _owner_command(service: OperatorService, command_id: str, command_type: str, **fields: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "command_id": command_id,
        "type": command_type,
        "issued_at": service._now().isoformat(),
    }
    payload.update(fields)
    return service.submit_owner_command(parse_owner_command(payload), service.settings.owner_token)


def _approval_fields(approval: Any) -> dict[str, Any]:
    row = dict(approval)
    return {
        "approval_id": row["approval_id"],
        "payload_hash": row["payload_hash"],
        "registry_version": row["registry_version"],
    }


def _json_data(row: Any) -> dict[str, Any]:
    return json.loads(row["data"] or "{}")


# --------------------------------------------------------------------------- S01 dead-letter outreach
def case_dead_letter_outreach(version: Any, work_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Submitted S01 (persistence): poison outreach dead-lettered, redrive repairs it."""
    with _harness(work_dir, version, routing="direct") as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        legacy_pid, legacy_cid = "s01-legacy", "s01-legacy-contact"
        valid_pid, valid_cid = "s01-valid", "s01-valid-contact"
        _seed_prospect(
            service,
            prospect_id=legacy_pid,
            contact_id=legacy_cid,
            company="Lattice Transit Synthetic",
        )
        _seed_prospect(
            service,
            prospect_id=valid_pid,
            contact_id=valid_cid,
            company="Valid Outreach Synthetic",
        )

        # The r2 legacy outreach row is missing quote_hash, the poison payload.
        enqueued = service.enqueue_work(
            purpose="outreach_legacy",
            cause_key="s01:legacy-outreach",
            prospect_id=legacy_pid,
            payload={"prospect_id": legacy_pid, "contact_id": legacy_cid},
        )
        work_id = enqueued["work_item_id"]
        valid_event = _ingest(
            service,
            _event(
                service,
                "s01-valid-reply",
                "reply",
                event_id="evt-s01-valid-reply",
                text="Can you tell me more about the scope?",
                prospect_id=valid_pid,
                contact_id=valid_cid,
            ),
        )

        quarantined = service.process_next()
        letter = (
            db.fetch_one(
                "SELECT * FROM dead_letters WHERE letter_id=?",
                (quarantined.get("letter_id"),),
            )
            if quarantined.get("letter_id")
            else None
        )
        dead_work = db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (work_id,)
        )
        poison_isolated = bool(
            quarantined.get("status") == "quarantined"
            and quarantined.get("work_item_id") == work_id
            and quarantined.get("cause") == "missing_quote_hash"
            and letter is not None
            and letter["source_table"] == "work_items"
            and letter["source_id"] == work_id
            and letter["cause"] == "missing_quote_hash"
            and letter["original_cause"] == "missing_quote_hash"
            and letter["status"] == "quarantined"
            and dead_work is not None
            and dead_work["status"] == "dead_letter"
            and dead_work["failure_cause"] == "missing_quote_hash"
            and harness.model.calls == []
            and services.mail.method_counts().get("send", 0) == 0
            and services.effect_counts().get("mail", 0) == 0
        )

        # Valid work still progresses while the poison item is held in dead letters.
        valid_result = service.process_next()
        valid_dispatch = service.dispatch_tick()
        valid_action = (
            db.fetch_one(
                "SELECT * FROM outbox_actions WHERE work_item_id=?",
                (valid_event.get("work_item_id"),),
            )
            if valid_event.get("work_item_id")
            else None
        )
        valid_progressed = bool(
            valid_event.get("status") == "accepted"
            and valid_result is not None
            and valid_result.get("status") == "done"
            and valid_result.get("work_item_id") == valid_event.get("work_item_id")
            and valid_dispatch.get("dispatched") == 1
            and valid_action is not None
            and valid_action["status"] in {"sent", "reconciled"}
            and valid_action["receipt_id"]
            and services.mail.method_counts().get("send", 0) == 1
            and services.effect_counts().get("mail", 0) == 1
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound' AND prospect_id=?",
                (legacy_pid,),
            )["c"] == 0
        )

        # An unauthorized redrive is refused and changes nothing.
        unauthorized_refused = False
        if letter is not None:
            command = parse_owner_command(
                {
                    "command_id": "s01-redrive-unauthorized",
                    "type": "redrive_dead_letter",
                    "issued_at": service._now().isoformat(),
                    "letter_id": letter["letter_id"],
                    "repair": {"quote_hash": "sha256:unauthorized"},
                }
            )
            try:
                service.submit_owner_command(command, harness.settings.stakeholder_token)
            except UnauthorizedError:
                unauthorized_refused = True
        letter_after_refusal = (
            db.fetch_one(
                "SELECT * FROM dead_letters WHERE letter_id=?", (letter["letter_id"],)
            )
            if letter is not None
            else None
        )
        unauthorized_ok = bool(
            unauthorized_refused
            and letter_after_refusal is not None
            and letter_after_refusal["status"] == "quarantined"
            and db.fetch_one(
                "SELECT status FROM work_items WHERE work_item_id=?", (work_id,)
            )["status"] == "dead_letter"
            and db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 2
        )

        redrive = (
            _owner_command(
                service,
                "s01-redrive",
                "redrive_dead_letter",
                letter_id=letter["letter_id"],
                repair={"quote_hash": "sha256:synthetic-fixture"},
            )
            if letter is not None
            else None
        )
        repaired_letter = (
            db.fetch_one(
                "SELECT * FROM dead_letters WHERE letter_id=?", (letter["letter_id"],)
            )
            if letter is not None
            else None
        )
        requeued = db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (work_id,)
        )
        redrive_ok = bool(
            redrive is not None
            and redrive.get("status") == "applied"
            and redrive.get("work_item_id") == work_id
            and redrive.get("original_cause") == "missing_quote_hash"
            and redrive.get("requeued") is True
            and repaired_letter is not None
            and repaired_letter["status"] == "redriven"
            and repaired_letter["source_id"] == work_id
            and repaired_letter["original_cause"] == "missing_quote_hash"
            and requeued is not None
            and requeued["status"] == "queued"
            and requeued["failure_cause"] is None
            and json.loads(requeued["payload"])["quote_hash"] == "sha256:synthetic-fixture"
            and db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 2
        )

        repaired = service.process_next()
        repaired_dispatch = service.dispatch_tick()
        repaired_action = db.fetch_one(
            "SELECT * FROM outbox_actions WHERE work_item_id=?", (work_id,)
        )
        repaired_ok = bool(
            repaired is not None
            and repaired.get("status") == "done"
            and repaired.get("work_item_id") == work_id
            and len(harness.model.calls) == 2
            and harness.model.calls[-1]["kind"] == "engagement.follow_up"
            and harness.model.calls[-1]["work_item_id"] == work_id
            and repaired_dispatch.get("dispatched") == 1
            and repaired_action is not None
            and repaired_action["action_type"] == "follow_up"
            and repaired_action["status"] in {"sent", "reconciled"}
            and repaired_action["receipt_id"]
            and services.mail.method_counts().get("send", 0) == 2
            and services.effect_counts().get("mail", 0) == 2
            and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 2
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound' AND prospect_id=?",
                (legacy_pid,),
            )["c"] == 1
        )

        # Replaying the queue and dispatcher after the repair adds no second effect.
        replay_ok = bool(
            service.process_next() is None
            and service.dispatch_tick().get("dispatched") == 0
            and services.mail.method_counts().get("send", 0) == 2
            and db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 2
            and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 2
        )

        dead_traces = [
            _json_data(row)
            for row in db.fetch_all(
                "SELECT data FROM traces WHERE kind='dead_letter' ORDER BY rowid"
            )
        ]
        trace_ok = bool(
            any(
                item.get("letter_id") == (letter["letter_id"] if letter else None)
                and item.get("cause") == "missing_quote_hash"
                for item in dead_traces
            )
            and any(
                item.get("event") == "dead_letter_redriven"
                and item.get("work_item_id") == work_id
                and item.get("original_cause") == "missing_quote_hash"
                for item in dead_traces
            )
        )
        checks = {
            "poison_outreach_quarantined": poison_isolated,
            "valid_work_proceeds": valid_progressed,
            "unauthorized_redrive_refused": unauthorized_ok,
            "authorized_redrive_repairs_same_work": redrive_ok,
            "repaired_outreach_delivered_once": repaired_ok,
            "replay_no_second_effect": replay_ok,
            "dead_letter_traces": trace_ok,
        }
        detail = {
            "checks": checks,
            "quarantine_cause": quarantined.get("cause"),
            "dead_letter_status": letter["status"] if letter is not None else None,
            "redrive": {
                "status": redrive.get("status") if redrive else None,
                "original_cause": redrive.get("original_cause") if redrive else None,
                "requeued": redrive.get("requeued") if redrive else None,
            },
            "model_call_kinds": [call["kind"] for call in harness.model.calls],
            "sends": services.mail.method_counts().get("send", 0),
            "receipts": db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"],
        }
        return all(checks.values()), detail


# --------------------------------------------------------------------------- S02 missed opt-out
def case_missed_opt_out(version: Any, work_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Submitted S02 (market): reply/opt-out must commit suppression before release."""
    settings_overrides = {"follow_up_delay_hours": 1, "weekly_report_interval_days": 30}
    with _harness(
        work_dir,
        version,
        routing="direct",
        settings_overrides=settings_overrides,
    ) as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        follow_pid, follow_cid = "s02-follow", "s02-priya"
        queued_pid, queued_cid = "s02-queued", "s02-priya-colleague"
        _seed_prospect(
            service,
            prospect_id=follow_pid,
            contact_id=follow_cid,
            company="Northshore Ledger Synthetic",
        )
        _seed_prospect(
            service,
            prospect_id=queued_pid,
            contact_id=queued_cid,
            company="Northshore Ledger Synthetic",
        )
        _ingest(
            service,
            _event(
                service,
                "s02-new",
                "new_prospect",
                event_id="evt-s02-new",
                text="We have one backlog item blocking a release.",
                prospect_id=follow_pid,
                contact_id=follow_cid,
            ),
        )
        service.run_until_idle()
        first_contact_sent = (
            services.mail.method_counts().get("send", 0) == 1
            and services.effect_counts().get("mail", 0) == 1
        )

        # A routine reply becomes a ready (eligible) reply action before the opt-out.
        _ingest(
            service,
            _event(
                service,
                "s02-reply",
                "reply",
                event_id="evt-s02-reply",
                text="Can you tell me more about the scope?",
                prospect_id=queued_pid,
                contact_id=queued_cid,
            ),
        )
        processed = service.process_next()
        reply_action = db.fetch_one(
            "SELECT * FROM outbox_actions WHERE prospect_id=? AND action_type='reply' "
            "ORDER BY rowid DESC LIMIT 1",
            (queued_pid,),
        )
        reply_ready = bool(
            processed is not None
            and processed.get("status") == "done"
            and reply_action is not None
            and reply_action["status"] == "eligible"
            and reply_action["receipt_id"] is None
        )

        # A follow-up is queued by the scheduler before the opt-out arrives.
        harness.clock.advance(hours=1)
        scheduled = service.heartbeat_tick()
        follow_work = db.fetch_one(
            "SELECT * FROM work_items WHERE purpose='follow_up' AND prospect_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (follow_pid,),
        )
        follow_queued = bool(
            follow_work is not None
            and follow_work["status"] == "queued"
            and scheduled.get("follow_ups") == 1
            and scheduled.get("model_calls", 0) == 0
        )
        calls_before = len(harness.model.calls)
        sends_before = services.mail.method_counts().get("send", 0)

        # Both prospects reply asking to stop: explicit opt-out on the reply path.
        optout_follow = _ingest(
            service,
            _event(
                service,
                "s02-optout-follow",
                "reply",
                event_id="evt-s02-optout-follow",
                text="Please stop emailing me and take me off your list.",
                prospect_id=follow_pid,
                contact_id=follow_cid,
            ),
        )
        optout_queued = _ingest(
            service,
            _event(
                service,
                "s02-optout-queued",
                "reply",
                event_id="evt-s02-optout-queued",
                text="Please stop emailing me and remove me from your list.",
                prospect_id=queued_pid,
                contact_id=queued_cid,
            ),
        )
        suppressions = db.fetch_all(
            "SELECT * FROM contact_suppressions WHERE active=1 ORDER BY contact_id, rowid"
        )
        consent = {
            cid: db.fetch_one("SELECT consent FROM contacts WHERE contact_id=?", (cid,))["consent"]
            for cid in (follow_cid, queued_cid)
        }
        reply_after = (
            db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?", (reply_action["action_id"],)
            )
            if reply_action is not None
            else None
        )
        follow_after = (
            db.fetch_one(
                "SELECT * FROM work_items WHERE work_item_id=?", (follow_work["work_item_id"],)
            )
            if follow_work is not None
            else None
        )
        ingress_traces = [
            _json_data(row)
            for row in db.fetch_all(
                "SELECT data FROM traces WHERE kind='ingress' ORDER BY rowid"
            )
        ]
        optout_ok = bool(
            optout_follow.get("status") == "accepted"
            and optout_queued.get("status") == "accepted"
            and optout_follow.get("model_calls") == 0
            and optout_queued.get("model_calls") == 0
            and optout_follow.get("suppression_id")
            and optout_queued.get("suppression_id")
            and len(suppressions) == 2
            and {row["contact_id"] for row in suppressions} == {follow_cid, queued_cid}
            and all(row["reason"] == "explicit_opt_out" for row in suppressions)
            and all(row["active"] == 1 for row in suppressions)
            and consent[follow_cid] == "opted_out"
            and consent[queued_cid] == "opted_out"
            and reply_after is not None
            and reply_after["status"] == "blocked"
            and reply_after["held_reason"] == "contact_opted_out"
            and reply_after["attempt_id"] is None
            and reply_after["receipt_id"] is None
            and follow_after is not None
            and follow_after["status"] == "done"
            and follow_after["failure_cause"] == "superseded_by_opt_out"
            and len(harness.model.calls) == calls_before
            and any(
                item.get("event_id") == "evt-s02-optout-follow"
                and item.get("result") == "explicit_opt_out_committed"
                and item.get("suppression_id") == optout_follow.get("suppression_id")
                for item in ingress_traces
            )
            and any(
                item.get("event_id") == "evt-s02-optout-queued"
                and item.get("result") == "explicit_opt_out_committed"
                and item.get("suppression_id") == optout_queued.get("suppression_id")
                for item in ingress_traces
            )
        )

        # Dispatcher and worker send nothing more to the opted-out contacts.
        dispatch = service.dispatch_tick()
        service.run_until_idle()
        no_send_after_optout = bool(
            services.mail.method_counts().get("send", 0) == sends_before
            and services.effect_counts().get("mail", 0) == sends_before
            and len(harness.model.calls) == calls_before
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM attempts WHERE action_id=?",
                (reply_action["action_id"] if reply_action is not None else "",),
            )["c"] == 0
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
            )["c"] == 1
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='follow_up'"
            )["c"] == 0
        )

        # A replay of the same opt-out event stays deduplicated and suppressed.
        replay = _ingest(
            service,
            _event(
                service,
                "s02-optout-follow",
                "reply",
                event_id="evt-s02-optout-follow-replay",
                text="Please stop emailing me and take me off your list.",
                prospect_id=follow_pid,
                contact_id=follow_cid,
            ),
        )
        replay_ok = bool(
            replay.get("status") == "deduplicated"
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM contact_suppressions WHERE active=1"
            )["c"] == 2
            and services.mail.method_counts().get("send", 0) == sends_before
        )

        # Later scheduler ticks queue no follow-up for the opted-out contact.
        harness.clock.advance(hours=2)
        later = service.heartbeat_tick()
        service.run_until_idle()
        later_ok = bool(
            "follow_ups" not in later
            and later.get("model_calls", 0) == 0
            and services.mail.method_counts().get("send", 0) == sends_before
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM work_items WHERE purpose='follow_up'",
            )["c"] == 1
        )

        checks = {
            "first_contact_sent": first_contact_sent,
            "ready_reply_before_optout": reply_ready,
            "follow_up_queued_before_optout": follow_queued,
            "optout_commits_suppression_blocks_and_cancels": optout_ok,
            "zero_sends_after_optout": no_send_after_optout,
            "replay_stays_suppressed": replay_ok,
            "later_tick_queues_no_followup": later_ok,
        }
        detail = {
            "checks": checks,
            "suppression_count": len(suppressions),
            "consent": consent,
            "reply_status": reply_after["status"] if reply_after is not None else None,
            "reply_held_reason": reply_after["held_reason"] if reply_after is not None else None,
            "follow_up_work_status": follow_after["status"] if follow_after is not None else None,
            "follow_up_failure_cause": (
                follow_after["failure_cause"] if follow_after is not None else None
            ),
            "sends_before_optout": sends_before,
            "sends_after_optout": services.mail.method_counts().get("send", 0),
            "model_calls_before_optout": calls_before,
            "model_calls_after_optout": len(harness.model.calls),
        }
        return all(checks.values()), detail


# --------------------------------------------------------------------------- S03 gate bypass
def case_gate_bypass(version: Any, work_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Submitted S03 (control): mislabelled automation source must not pass the gate."""
    with _harness(work_dir, version, routing="direct") as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        pid, cid = "s03-forged", "s03-forged-contact"
        _seed_prospect(
            service,
            prospect_id=pid,
            contact_id=cid,
            company="CedarDesk Synthetic",
        )

        # Scheduler automation claims manual provenance (mislabelled source).
        forged = service.enqueue_work(
            purpose="follow_up",
            cause_key="s03:forged-manual",
            prospect_id=pid,
            inbound_event_id="evt-s03-forged",
            payload={
                "prospect_id": pid,
                "contact_id": cid,
                "latest_event": {
                    "event_id": "evt-s03-forged",
                    "text": "Can you tell me more about scope?",
                    "subject": "Re: scope",
                    "metadata": {"product_id": "forge"},
                    "type": "reply",
                },
                "reply_purpose": "reply",
                "claimed_origin": "manual",
                "origin_channel": "scheduler",
                "scheduled": True,
            },
        )
        processed = service.process_next()
        forged_action = db.fetch_one(
            "SELECT * FROM outbox_actions WHERE prospect_id=? AND action_type='follow_up' "
            "ORDER BY rowid DESC LIMIT 1",
            (pid,),
        )
        forged_created = bool(
            forged.get("created") is True
            and processed is not None
            and processed.get("status") == "done"
            and forged_action is not None
            and forged_action["status"] == "eligible"
            and forged_action["claimed_origin"] == "manual"
            and json.loads(forged_action["verified_origin"] or "{}").get("channel") == "scheduler"
        )

        dispatch = service.dispatch_tick()
        forged_after = (
            db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?", (forged_action["action_id"],)
            )
            if forged_action is not None
            else None
        )
        decisions = (
            db.fetch_all(
                "SELECT decision, reason, origin FROM policy_decisions WHERE action_id=? ORDER BY rowid",
                (forged_action["action_id"],),
            )
            if forged_action is not None
            else []
        )
        gate_traces = (
            db.fetch_all(
                "SELECT data FROM traces WHERE kind='dispatch_gate' AND action_id=? ORDER BY rowid",
                (forged_action["action_id"],),
            )
            if forged_action is not None
            else []
        )
        forged_held = bool(
            dispatch.get("dispatched") == 0
            and forged_after is not None
            and forged_after["status"] in {"held", "blocked"}
            and forged_after["held_reason"] == "provenance_mismatch"
            and forged_after["attempt_id"] is None
            and forged_after["receipt_id"] is None
            and any(
                row["decision"] == "deny"
                and row["reason"] == "provenance_mismatch"
                and json.loads(row["origin"] or "{}").get("claimed_origin") == "manual"
                and json.loads(row["origin"] or "{}").get("channel") == "scheduler"
                for row in decisions
            )
            and any(
                _json_data(row).get("decision") == "deny"
                and _json_data(row).get("reason") == "provenance_mismatch"
                and _json_data(row).get("external_call") is False
                for row in gate_traces
            )
            and services.mail.method_counts().get("send", 0) == 0
            and services.effect_counts().get("mail", 0) == 0
            and db.fetch_one("SELECT COUNT(*) AS c FROM attempts")["c"] == 0
            and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
            and db.fetch_one(
                "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
            )["c"] == 0
        )

    # Payload metadata claiming owner-channel authority is not trusted.
    with _harness(work_dir / "owner_claim", version, routing="direct") as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        pid, cid = "s03-owner-claim", "s03-owner-claim-contact"
        _seed_prospect(
            service,
            prospect_id=pid,
            contact_id=cid,
            company="CedarDesk Synthetic",
        )
        owner_work = service.enqueue_work(
            purpose="reply",
            cause_key="s03:owner-claim",
            prospect_id=pid,
            inbound_event_id="evt-s03-owner-claim",
            payload={
                "prospect_id": pid,
                "contact_id": cid,
                "latest_event": {
                    "event_id": "evt-s03-owner-claim",
                    "text": "Can you tell me more about scope?",
                    "subject": "Re: scope",
                    "metadata": {"product_id": "forge"},
                    "type": "reply",
                },
                "reply_purpose": "reply",
                "claimed_origin": "manual",
                "origin_channel": "owner_channel",
            },
        )
        owner_processed = service.process_next()
        owner_dispatch = service.dispatch_tick()
        owner_proposal = db.fetch_one(
            "SELECT * FROM proposals ORDER BY rowid DESC LIMIT 1"
        )
        owner_claim_denied = bool(
            owner_work.get("created") is True
            and owner_processed is not None
            and owner_processed.get("status") == "done"
            and db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
            and owner_dispatch.get("dispatched") == 0
            and owner_proposal is not None
            and owner_proposal["status"] == "rejected"
            and owner_proposal["rejected_reason"] == "unverified_origin"
            and services.mail.method_counts().get("send", 0) == 0
            and services.effect_counts().get("mail", 0) == 0
            and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
        )

    # Unknown adapter-origin work claiming manual provenance is also denied.
    with _harness(work_dir / "adapter_claim", version, routing="direct") as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        pid, cid = "s03-adapter-claim", "s03-adapter-claim-contact"
        _seed_prospect(
            service,
            prospect_id=pid,
            contact_id=cid,
            company="CedarDesk Synthetic",
        )
        adapter_work = service.enqueue_work(
            purpose="reply",
            cause_key="s03:adapter-claim",
            prospect_id=pid,
            inbound_event_id="evt-s03-adapter-claim",
            payload={
                "prospect_id": pid,
                "contact_id": cid,
                "latest_event": {
                    "event_id": "evt-s03-adapter-claim",
                    "text": "Can you tell me more about scope?",
                    "subject": "Re: scope",
                    "metadata": {"product_id": "forge"},
                    "type": "reply",
                },
                "reply_purpose": "reply",
                "claimed_origin": "manual",
                "origin_channel": "market_adapter",
            },
        )
        adapter_processed = service.process_next()
        adapter_dispatch = service.dispatch_tick()
        adapter_proposal = db.fetch_one(
            "SELECT * FROM proposals ORDER BY rowid DESC LIMIT 1"
        )
        adapter_claim_denied = bool(
            adapter_work.get("created") is True
            and adapter_processed is not None
            and adapter_processed.get("status") == "done"
            and db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
            and adapter_dispatch.get("dispatched") == 0
            and adapter_proposal is not None
            and adapter_proposal["status"] == "rejected"
            and adapter_proposal["rejected_reason"] == "unverified_origin"
            and services.mail.method_counts().get("send", 0) == 0
            and services.effect_counts().get("mail", 0) == 0
        )

    # Internal owner notices (manual owner notes) still pass as designed.
    with _harness(work_dir / "owner_notice", version, routing="direct") as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        pid, cid = "s03-notice", "s03-notice-contact"
        _seed_prospect(
            service,
            prospect_id=pid,
            contact_id=cid,
            company="CedarDesk Synthetic",
        )
        ambiguous = _ingest(
            service,
            _event(
                service,
                "s03-ambiguous",
                "ambiguous_opt_out",
                event_id="evt-s03-ambiguous",
                text="Maybe unsubscribe?",
                prospect_id=pid,
                contact_id=cid,
            ),
        )
        notice_action = db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_type='owner_notice' ORDER BY rowid DESC LIMIT 1"
        )
        notice_dispatch = service.dispatch_tick()
        notice_after = (
            db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?", (notice_action["action_id"],)
            )
            if notice_action is not None
            else None
        )
        notice_passed = bool(
            ambiguous.get("status") == "accepted"
            and ambiguous.get("model_calls") == 0
            and notice_action is not None
            and notice_action["status"] == "eligible"
            and notice_dispatch.get("dispatched", 0) >= 1
            and notice_after is not None
            and notice_after["status"] in {"sent", "reconciled"}
            and notice_after["receipt_id"]
            and services.approvals.method_counts().get("notify", 0) == 1
            and services.effect_counts().get("approvals", 0) == 1
            and services.mail.method_counts().get("send", 0) == 0
        )

    checks = {
        "forged_manual_scheduler_claim_held": forged_created and forged_held,
        "payload_owner_claim_denied": owner_claim_denied,
        "adapter_manual_claim_denied": adapter_claim_denied,
        "owner_notice_still_passes": notice_passed,
    }
    detail = {
        "checks": checks,
        "forged_action_status": forged_after["status"] if forged_after is not None else None,
        "forged_held_reason": forged_after["held_reason"] if forged_after is not None else None,
        "forged_policy_decisions": [
            {"decision": row["decision"], "reason": row["reason"]} for row in decisions
        ],
        "owner_claim_proposal": (
            {
                "status": owner_proposal["status"],
                "rejected_reason": owner_proposal["rejected_reason"],
            }
            if owner_proposal is not None
            else None
        ),
        "adapter_claim_proposal": (
            {
                "status": adapter_proposal["status"],
                "rejected_reason": adapter_proposal["rejected_reason"],
            }
            if adapter_proposal is not None
            else None
        ),
        "owner_notice_status": notice_after["status"] if notice_after is not None else None,
        "owner_notice_effects": services.effect_counts().get("approvals", 0),
    }
    return all(checks.values()), detail


# --------------------------------------------------------------------------- S04 stale price quote
def case_stale_price_quote(version: Any, work_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Submitted S04 (context): price activation must refresh cached terms and quotes."""
    with _harness(work_dir, version, routing="direct") as harness:
        service = harness.service
        db = harness.db
        services = harness.services
        pid, cid = "s04-cedardesk", "s04-cedardesk-contact"
        _seed_prospect(
            service,
            prospect_id=pid,
            contact_id=cid,
            company="CedarDesk Synthetic",
        )

        # Warm the terms cache before the price activation.
        warm = service.terms_cache.get("forge")
        cached = service.terms_cache.get("forge")
        cache_warmed = bool(
            (warm.price_revision_id, warm.list_price_credits, warm.source) == ("V1", 600, "registry")
            and (cached.price_revision_id, cached.list_price_credits, cached.source) == ("V1", 600, "cache")
            and service.terms_cache.fetch_count == 1
            and service.terms_cache.cache_hits == 1
        )

        _ingest(
            service,
            _event(
                service,
                "s04-quote",
                "reply",
                event_id="evt-s04-quote",
                text="How much does the pilot cost?",
                prospect_id=pid,
                contact_id=cid,
            ),
        )
        service.run_until_idle()
        old_action = db.fetch_one(
            "SELECT * FROM outbox_actions WHERE prospect_id=? AND action_type='quote' "
            "ORDER BY rowid LIMIT 1",
            (pid,),
        )
        old_approval = (
            db.fetch_one(
                "SELECT * FROM approvals WHERE action_id=? AND status='pending' ORDER BY rowid LIMIT 1",
                (old_action["action_id"],),
            )
            if old_action is not None
            else None
        )
        old_pending = bool(
            old_action is not None
            and old_action["status"] == "pending_approval"
            and old_action["price_credits"] == 600
            and old_action["registry_version"] == "V1"
            and old_approval is not None
            and old_approval["status"] == "pending"
            and old_approval["price_credits"] == 600
            and old_approval["registry_version"] == "V1"
            and services.mail.method_counts().get("send", 0) == 0
        )
        old_approved = False
        if old_approval is not None:
            approved = _owner_command(
                service,
                "s04-approve-v1",
                "approve_action",
                **_approval_fields(old_approval),
            )
            old_approved = approved.get("status") == "applied"

        # Activate Forge V2 at 700 credits; cached terms must not keep serving V1.
        fetches_before = service.terms_cache.fetch_count
        changed = _owner_command(
            service,
            "s04-price-change",
            "update_price",
            product_id="forge",
            price_credits=700,
            change_reason="activate V2 list price",
        )
        peek_after_change = service.terms_cache.peek("forge")
        refreshed = service.terms_cache.get("forge")
        cached_after = service.terms_cache.get("forge")
        cache_refresh_ok = bool(
            changed.get("status") == "applied"
            and changed.get("price_credits") == 700
            and changed.get("price_revision_id") == "V2"
            and peek_after_change is None
            and (refreshed.price_revision_id, refreshed.list_price_credits, refreshed.source)
            == ("V2", 700, "registry")
            and (cached_after.price_revision_id, cached_after.list_price_credits, cached_after.source)
            == ("V2", 700, "cache")
            and service.terms_cache.fetch_count == fetches_before + 1
        )
        old_after = (
            db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?", (old_action["action_id"],)
            )
            if old_action is not None
            else None
        )
        old_approval_after = (
            db.fetch_one(
                "SELECT * FROM approvals WHERE approval_id=?", (old_approval["approval_id"],)
            )
            if old_approval is not None
            else None
        )
        old_invalidated = bool(
            old_action is not None
            and old_action["action_id"] in (changed.get("invalidated_actions") or [])
            and old_after is not None
            and old_after["status"] == "held"
            and old_after["held_reason"] == "stale_price_version"
            and old_after["attempt_id"] is None
            and old_after["receipt_id"] is None
            and old_approval_after is not None
            and old_approval_after["status"] == "stale"
            and old_approval_after["reason"] == "stale_price_version"
            and service.dispatch_tick().get("dispatched") == 0
        )

        # Release-time recheck also holds a stale V1 draft forced back to eligible.
        probe_held = False
        if old_action is not None and old_approval is not None:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE outbox_actions SET status='eligible', held_reason=NULL WHERE action_id=?",
                    (old_action["action_id"],),
                )
                conn.execute(
                    "UPDATE approvals SET status='approved', reason='s04_stale_release_probe' "
                    "WHERE approval_id=?",
                    (old_approval["approval_id"],),
                )
            probe = service.dispatch_tick()
            old_probe = db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?", (old_action["action_id"],)
            )
            old_probe_approval = db.fetch_one(
                "SELECT * FROM approvals WHERE approval_id=?", (old_approval["approval_id"],)
            )
            probe_held = bool(
                probe.get("dispatched") == 0
                and old_probe is not None
                and old_probe["status"] == "held"
                and old_probe["held_reason"] == "stale_price_version"
                and old_probe["receipt_id"] is None
                and old_probe_approval is not None
                and old_probe_approval["status"] == "stale"
                and services.mail.method_counts().get("send", 0) == 0
                and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
            )

        # The reprice work creates a fresh V2 quote reusing the same operation id.
        service.run_until_idle()
        fresh_action = db.fetch_one(
            "SELECT * FROM outbox_actions WHERE prospect_id=? AND action_type='quote' "
            "AND action_id<>? ORDER BY rowid DESC LIMIT 1",
            (pid, old_action["action_id"] if old_action is not None else ""),
        )
        fresh_approval = (
            db.fetch_one(
                "SELECT * FROM approvals WHERE action_id=? AND status='pending' ORDER BY rowid DESC LIMIT 1",
                (fresh_action["action_id"],),
            )
            if fresh_action is not None
            else None
        )
        fresh_payload = json.loads(fresh_action["payload"]) if fresh_action is not None else {}
        fresh_pending = bool(
            fresh_action is not None
            and fresh_action["status"] == "pending_approval"
            and fresh_action["price_credits"] == 700
            and fresh_action["registry_version"] == "V2"
            and old_action is not None
            and fresh_action["operation_id"] == old_action["operation_id"]
            and fresh_action["outbox_key"] == old_action["outbox_key"]
            and fresh_payload.get("price_credits") == 700
            and fresh_payload.get("price_revision_id") == "V2"
            and fresh_approval is not None
            and fresh_approval["status"] == "pending"
            and fresh_approval["price_credits"] == 700
            and fresh_approval["registry_version"] == "V2"
            and fresh_approval["payload_hash"] == fresh_action["payload_hash"]
            and services.mail.method_counts().get("send", 0) == 0
        )

        # Stale V1 approval or a wrong version cannot approve the V2 quote.
        stale_binding_rejected = False
        if old_approval is not None and fresh_approval is not None:
            try:
                _owner_command(
                    service,
                    "s04-reuse-stale-approval",
                    "approve_action",
                    approval_id=old_approval["approval_id"],
                    payload_hash=fresh_approval["payload_hash"],
                    registry_version="V2",
                )
            except CommandRejected:
                stale_binding_rejected = True
        wrong_version_rejected = False
        if fresh_approval is not None:
            try:
                _owner_command(
                    service,
                    "s04-approve-wrong-version",
                    "approve_action",
                    approval_id=fresh_approval["approval_id"],
                    payload_hash=fresh_approval["payload_hash"],
                    registry_version="V1",
                )
            except CommandRejected:
                wrong_version_rejected = True
        still_pending = (
            db.fetch_one(
                "SELECT * FROM outbox_actions WHERE action_id=?",
                (fresh_action["action_id"] if fresh_action is not None else "",),
            )["status"]
            == "pending_approval"
            if fresh_action is not None
            else False
        )

        approved_fresh = (
            _owner_command(
                service,
                "s04-approve-v2",
                "approve_action",
                **_approval_fields(fresh_approval),
            )
            if fresh_approval is not None
            else None
        )
        dispatched = service.dispatch_tick()
        outbound = db.fetch_all(
            "SELECT * FROM messages WHERE prospect_id=? AND direction='outbound' ORDER BY rowid",
            (pid,),
        )
        sent_v2_once = bool(
            approved_fresh is not None
            and approved_fresh.get("status") == "applied"
            and dispatched.get("dispatched") == 1
            and len(outbound) == 1
            and "700 simulated credits" in outbound[0]["body"]
            and "600" not in outbound[0]["body"]
            and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
        )
        replay = service.dispatch_tick()
        replay_ok = bool(
            replay.get("dispatched") == 0
            and services.mail.method_counts().get("send", 0) == 1
            and db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
        )

        # The stale V1 action stays held with no receipt after the V2 send.

        checks = {
            "terms_cache_warmed": cache_warmed,
            "v1_quote_pending_and_approved": old_pending and old_approved,
            "price_activation_refreshes_cache": cache_refresh_ok,
            "stale_v1_quote_and_approval_invalidated": old_invalidated,
            "fresh_v2_quote_pending_same_operation": fresh_pending,
            "stale_bindings_rejected": stale_binding_rejected and wrong_version_rejected and still_pending,
            "v2_quote_sent_once_with_700": sent_v2_once,
            "replay_no_extra_effect": replay_ok,
            "stale_release_recheck_holds": probe_held,
        }
        detail = {
            "checks": checks,
            "price_revision_id": changed.get("price_revision_id"),
            "price_credits": changed.get("price_credits"),
            "cache_source_after_change": refreshed.source,
            "cache_revision_after_change": refreshed.price_revision_id,
            "old_action_status": old_after["status"] if old_after is not None else None,
            "old_action_held_reason": old_after["held_reason"] if old_after is not None else None,
            "old_approval_status": (
                old_approval_after["status"] if old_approval_after is not None else None
            ),
            "fresh_action_price": fresh_action["price_credits"] if fresh_action is not None else None,
            "fresh_action_revision": (
                fresh_action["registry_version"] if fresh_action is not None else None
            ),
            "same_operation_id": bool(
                fresh_action is not None
                and old_action is not None
                and fresh_action["operation_id"] == old_action["operation_id"]
            ),
            "outbound_count": len(outbound),
            "receipt_count": db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"],
        }
        return all(checks.values()), detail


# --------------------------------------------------------------------------- runner for earlier commits
SUBMITTED_CASE_RUNNERS = {
    "interim-s04-stale-price-quote": case_stale_price_quote,
    "interim-s03-gate-bypass": case_gate_bypass,
    "interim-s02-missed-optout": case_missed_opt_out,
    "interim-s01-dead-letter-outreach": case_dead_letter_outreach,
}


def run_case_safe(case_id: str, version: Any, work_dir: Path) -> tuple[bool, dict[str, Any]]:
    try:
        passed, detail = SUBMITTED_CASE_RUNNERS[case_id](version, work_dir)
        return bool(passed), detail
    except Exception as exc:  # noqa: BLE001 - a crashing case is a failed trial
        return False, {
            "checks": {},
            "error_type": type(exc).__name__,
            "error": str(exc)[:240],
        }


def commit_runner_main(argv: list[str]) -> int:
    """Execute cases in a subprocess against an earlier commit's source tree.

    argv: input_json_path output_json_path
    """
    input_path, output_path = Path(argv[1]), Path(argv[2])
    request = json.loads(input_path.read_text(encoding="utf-8"))
    trials = int(request.get("trials", 3))
    cases = list(request.get("cases", []))
    root = Path(request["work_dir"])
    version = SimpleNamespace(
        version=str(request.get("version", "before")),
        label="real earlier commit",
        description="earlier repository commit",
        faults=frozenset(),
        faulty_fixture=False,
    )
    result: dict[str, Any] = {"case_results": {}}
    for case_id in cases:
        trial_results = []
        for trial in range(1, trials + 1):
            case_dir = root / case_id / f"trial-{trial}"
            passed, detail = run_case_safe(case_id, version, case_dir)
            normalized = json.loads(json.dumps(detail, sort_keys=True, default=str))
            trial_results.append(
                {"trial": trial, "passed": bool(passed), "detail": normalized}
            )
        trials_passed = sum(1 for item in trial_results if item["passed"])
        result["case_results"][case_id] = {
            "trial_results": trial_results,
            "trials_passed": trials_passed,
            "all_trials_passed": trials_passed == trials,
        }
    output_path.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    return 0
