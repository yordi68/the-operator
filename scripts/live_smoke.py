"""Live smoke test for the four default agents with a real model.

Runs one isolated local-profile scenario per default agent (Lead, Research,
Prospect Engagement, Pilot Delivery) against fake adapters and a temporary
SQLite database. Model credentials come only from ``OPERATOR_MODEL_API_KEY``,
``OPERATOR_MODEL_BASE_URL`` and ``OPERATOR_MODEL_NAME`` in the process
environment (for example via ``uv run --env-file .env scripts/live_smoke.py``)
and are never printed or written.

Exit status is non-zero if any role fails to produce a committed, valid
proposal. On failure the exact model output and parser rejection reasons are
printed for diagnosis; no policy, approval or parsing check is bypassed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from operator_agent.adapters.fakes import FakeServices
from operator_agent.config import Settings
from operator_agent.contracts import InboundEvent
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.approved import ApprovedChatModel
from operator_agent.persistence.db import Database
from operator_agent.registries.defaults import AGENTS_DEFAULT
from operator_agent.worker.service import OperatorService

PROPOSAL_KINDS = {a["agent_id"]: set(a.get("proposal_kinds") or []) for a in AGENTS_DEFAULT}

START = datetime(2026, 12, 23, 12, tzinfo=UTC)
OWNER_TOKEN = "synthetic-live-smoke-owner-token"
SOURCE_TOKEN = "synthetic-live-smoke-source-token"
STAKEHOLDER_TOKEN = "synthetic-live-smoke-stakeholder-token"


class RecordingModel:
    """Forward to the real adapter while capturing every reply and failure."""

    def __init__(self, inner: ApprovedChatModel, *, max_calls: int | None = None) -> None:
        self.inner = inner
        self.replies: list[dict[str, Any]] = []
        self.errors: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.calls_started = 0
        self.max_calls = max_calls
        # The service reads this to size output and spend reservations.
        self.min_output_tokens = inner.min_output_tokens

    def invoke(self, task):
        if self.max_calls is not None and self.calls_started >= self.max_calls:
            error = {
                "kind": task.kind,
                "agent_id": task.agent_id,
                "error_type": "LiveSmokeCallCap",
                "message": f"live smoke model call cap {self.max_calls} reached",
            }
            self.errors.append(error)
            raise RuntimeError(error["message"])
        self.calls_started += 1
        sections = []
        for section in task.sections or []:
            if isinstance(section, dict):
                sections.append(
                    {
                        "name": section.get("name"),
                        "text": str(section.get("text") or ""),
                    }
                )
            else:
                sections.append({"name": None, "text": str(section)})
        self.tasks.append(
            {
                "agent_id": task.agent_id,
                "kind": task.kind,
                "instructions": task.instructions,
                "sections": sections,
            }
        )
        try:
            response = self.inner.invoke(task)
        except Exception as exc:  # noqa: BLE001 - diagnostic capture, re-raised
            self.errors.append(
                {
                    "kind": task.kind,
                    "agent_id": task.agent_id,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }
            )
            raise
        self.replies.append(
            {
                "kind": task.kind,
                "agent_id": task.agent_id,
                "model": response.model,
                "output": response.output,
                "text": response.text,
                "reasoning_content": response.reasoning_content,
                "finish_reason": response.finish_reason,
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "cost_usd": response.usage.cost_usd,
            }
        )
        return response


@dataclass
class ScenarioResult:
    agent: str
    scenario: str
    tools_called: list[str] = field(default_factory=list)
    tool_denials: list[str] = field(default_factory=list)
    proposal_kinds: list[str] = field(default_factory=list)
    proposal_statuses: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    work_statuses: list[str] = field(default_factory=list)
    final_status: str = "no_proposal"
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    valid: bool = False
    model_calls: int = 0
    delegation_to: str | None = None
    checks: dict[str, bool] = field(default_factory=dict)
    invalid_reasons: list[dict[str, Any]] = field(default_factory=list)
    replies: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    error_traces: list[dict[str, Any]] = field(default_factory=list)
    delegation_traces: list[dict[str, Any]] = field(default_factory=list)
    task_summaries: list[dict[str, Any]] = field(default_factory=list)


def _settings(root: Path) -> Settings:
    settings = Settings(
        profile="local",
        db_path=root / "operator.sqlite",
        artifact_dir=root / "artifacts",
        offline=True,
        sandbox_only=True,
        auto_process=False,
        owner_token=OWNER_TOKEN,
        source_token=SOURCE_TOKEN,
        stakeholder_token=STAKEHOLDER_TOKEN,
        langfuse_enabled=False,
    )
    settings.ensure_dirs()
    return settings


def _seed_prospect(service: OperatorService, *, prospect_id: str, company: str) -> SimpleNamespace:
    contact_id = f"{prospect_id}-contact"
    contacts = [
        {
            "contact_id": contact_id,
            "name": "Casey Prospect",
            "role": "Engineering Lead",
            "email": f"{contact_id}@market.example",
            "consent": "unknown",
        }
    ]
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
    seeded = service.add_prospect(prospect, contacts, enqueue=False)
    return SimpleNamespace(
        prospect_id=prospect_id,
        contact_id=contact_id,
        opportunity_id=seeded["opportunity_id"],
        company=company,
    )


def _queue_specialist_work(
    service: OperatorService,
    *,
    prospect_id: str,
    opportunity_id: str,
    purpose: str,
    cause_key: str,
    payload: dict[str, Any],
    to_agent_id: str,
    task_kind: str,
    objective: str,
    input_refs: list[str],
) -> str:
    queued = service.enqueue_work(
        purpose=purpose,
        cause_key=cause_key,
        prospect_id=prospect_id,
        opportunity_id=opportunity_id,
        payload=payload,
    )
    work_item_id = queued["work_item_id"]
    control = service._control()
    service._save_checkpoint(
        work_item_id,
        {
            "stage": "awaiting_specialist",
            "agent_id": "lead",
            "delegation": {
                "delegation_id": f"del-{work_item_id}",
                "from_agent_id": "lead",
                "to_agent_id": to_agent_id,
                "task_kind": task_kind,
                "objective": objective,
                "input_refs": input_refs,
                "causal_work_item_id": work_item_id,
            },
            "control_version": int(control["control_version"]),
        },
    )
    return work_item_id


def _scenario_lead(service: OperatorService, clock: DeterministicClock) -> None:
    _seed_prospect(service, prospect_id="smoke-lead", company="Smoke Lead Team")
    clock.advance(days=7)
    service.heartbeat_tick()
    service.run_until_idle()


def _scenario_lead_delegation(service: OperatorService, clock: DeterministicClock) -> None:
    prospect = _seed_prospect(
        service, prospect_id="smoke-lead-delegation", company="Smoke Delegation Team"
    )
    event = InboundEvent(
        event_id="evt-smoke-lead-delegation",
        source="local_market",
        external_event_id="smoke-lead-delegation-1",
        type="new_prospect",
        received_at=clock.now(),
        prospect_id=prospect.prospect_id,
        contact_id=prospect.contact_id,
        text=(
            "We have one agreed backlog item with clear acceptance criteria and a synthetic "
            "fixture. We want to understand whether the Forge pilot fits our team and what "
            "the next step would be."
        ),
        metadata={
            "product_id": "forge",
            "company": "Smoke Delegation Team",
            "contact_name": "Casey Prospect",
            "contact_email": f"{prospect.contact_id}@market.example",
        },
    )
    service.ingest_event(event, SOURCE_TOKEN)
    service.process_next()


def _scenario_research(service: OperatorService, clock: DeterministicClock) -> None:
    prospect = _seed_prospect(service, prospect_id="smoke-research", company="Smoke Research Team")
    _queue_specialist_work(
        service,
        prospect_id=prospect.prospect_id,
        opportunity_id=prospect.opportunity_id,
        purpose="new_prospect",
        cause_key="live-smoke:research",
        payload={"prospect_id": prospect.prospect_id, "opportunity_id": prospect.opportunity_id},
        to_agent_id="research",
        task_kind="research.assess",
        objective="Assess whether the active Forge or acceptance-review offer fits this prospect.",
        input_refs=[prospect.prospect_id],
    )
    service.process_next()


def _scenario_engagement(service: OperatorService, clock: DeterministicClock) -> None:
    prospect = _seed_prospect(
        service, prospect_id="smoke-engagement", company="Smoke Engagement Team"
    )
    event = InboundEvent(
        event_id="evt-smoke-engagement-reply",
        source="local_market",
        external_event_id="smoke-engagement-reply-1",
        type="reply",
        received_at=clock.now(),
        prospect_id=prospect.prospect_id,
        contact_id=prospect.contact_id,
        text=(
            "Thanks for reaching out. What would the Forge pilot cost, and what is the "
            "next step to get started?"
        ),
        metadata={"product_id": "forge"},
    )
    service.ingest_event(event, SOURCE_TOKEN)
    service.run_until_idle()


def _scenario_pilot_delivery(service: OperatorService, clock: DeterministicClock) -> None:
    prospect = _seed_prospect(service, prospect_id="smoke-pilot", company="Smoke Pilot Team")
    pilot_id = f"pilot-{prospect.prospect_id}-forge"
    now_iso = clock.now().isoformat()
    with service.db.transaction() as conn:
        conn.execute(
            "INSERT INTO pilots(pilot_id, prospect_id, opportunity_id, product_id, scope, signed_by, "
            "signed_at, price_credits, terms_version, acceptance_reviewer, fixture_ref, "
            "acceptance_criteria, order_id, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pilot_id,
                prospect.prospect_id,
                prospect.opportunity_id,
                "forge",
                "one agreed backlog item",
                prospect.contact_id,
                now_iso,
                600,
                "V1",
                "Morgan Reviewer",
                "synthetic-fixture-v1",
                "",
                None,
                "signed",
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE opportunities SET stage='pilot_signed', product_id='forge', contact_id=? "
            "WHERE prospect_id=?",
            (prospect.contact_id, prospect.prospect_id),
        )
    _queue_specialist_work(
        service,
        prospect_id=prospect.prospect_id,
        opportunity_id=prospect.opportunity_id,
        purpose="pilot_signed",
        cause_key=f"live-smoke:pilot_signed:{pilot_id}",
        payload={
            "pilot_id": pilot_id,
            "prospect_id": prospect.prospect_id,
            "opportunity_id": prospect.opportunity_id,
            "contact_id": prospect.contact_id,
            "product_id": "forge",
        },
        to_agent_id="pilot_delivery",
        task_kind="pilot.prepare_order",
        objective="Prepare the pilot order from the signed terms and propose it for owner approval.",
        input_refs=[pilot_id],
    )
    service.process_next()


SCENARIOS = [
    ("lead", "weekly owner report", _scenario_lead),
    ("lead_delegation", "new prospect lead delegation", _scenario_lead_delegation),
    ("research", "research assessment", _scenario_research),
    ("prospect_engagement", "reply to prospect", _scenario_engagement),
    ("pilot_delivery", "prepare pilot order", _scenario_pilot_delivery),
]


def _run_scenario(
    agent: str,
    scenario: str,
    runner,
    *,
    root: Path,
    base_url: str,
    api_key: str,
    model_name: str,
    max_calls: int | None = None,
) -> ScenarioResult:
    clock = DeterministicClock(START)
    services = FakeServices(clock)
    settings = _settings(root)
    db = Database(settings.db_path)
    # Use the deployment's timeouts, prices and spend limits, not the defaults.
    from_env = Settings.from_profile("local")
    settings = replace(
        settings,
        **{
            name: getattr(from_env, name)
            for name in (
                "model_timeout_seconds",
                "model_retry_budget_seconds",
                "model_input_usd_per_1k",
                "model_output_usd_per_1k",
                "spend_total_usd",
                "spend_daily_usd",
                "spend_agent_daily_usd",
            )
        },
    )
    adapter = ApprovedChatModel(
        base_url=base_url,
        api_key=api_key,
        model_name=model_name,
        timeout=settings.model_timeout_seconds,
        retry_budget_seconds=settings.model_retry_budget_seconds,
        input_usd_per_1k=settings.model_input_usd_per_1k,
        output_usd_per_1k=settings.model_output_usd_per_1k,
    )
    model = RecordingModel(adapter, max_calls=max_calls)
    service = OperatorService(db=db, services=services, model=model, settings=settings)
    try:
        runner(service, clock)
        tool_rows = db.fetch_all(
            "SELECT agent_id, tool_name, allowed, reason FROM tool_invocations ORDER BY id"
        )
        proposal_rows = db.fetch_all(
            "SELECT proposal_id, kind, status, payload FROM proposals ORDER BY rowid"
        )
        work_rows = db.fetch_all(
            "SELECT work_item_id, purpose, status, failure_cause FROM work_items ORDER BY rowid"
        )
        trace_rows = db.fetch_all(
            "SELECT agent_id, data FROM traces WHERE kind='proposal' ORDER BY rowid"
        )
        delegation_rows = db.fetch_all(
            "SELECT agent_id, data FROM traces WHERE kind='delegation' ORDER BY rowid"
        )
        action_rows = db.fetch_all(
            "SELECT action_type, status FROM outbox_actions ORDER BY rowid"
        )
        error_rows = db.fetch_all(
            "SELECT agent_id, data FROM traces WHERE kind='error' ORDER BY rowid"
        )
    finally:
        try:
            service.close()
        finally:
            adapter.close()

    result = ScenarioResult(agent=agent, scenario=scenario)
    result.model_calls = model.calls_started
    result.tools_called = [
        f"{row['agent_id']}:{row['tool_name']}"
        for row in tool_rows
        if row["allowed"]
    ]
    result.tool_denials = [
        f"{row['agent_id']}:{row['tool_name']}:{row['reason']}"
        for row in tool_rows
        if not row["allowed"]
    ]
    result.work_statuses = [
        f"{row['purpose']}={row['status']}"
        + (f"({row['failure_cause']})" if row["failure_cause"] else "")
        for row in work_rows
    ]
    result.actions = [f"{row['action_type']}={row['status']}" for row in action_rows]
    result.replies = list(model.replies)
    result.errors = list(model.errors)
    result.task_summaries = [
        {
            "agent_id": task.get("agent_id"),
            "kind": task.get("kind"),
            "section_names": [
                section.get("name") for section in task.get("sections") or []
            ],
            "lead_delegation": next(
                (
                    section.get("text")
                    for section in task.get("sections") or []
                    if section.get("name") == "lead_delegation"
                ),
                None,
            ),
        }
        for task in model.tasks
    ]
    for row in error_rows:
        try:
            data = json.loads(row["data"] or "{}")
        except Exception:
            data = {}
        result.error_traces.append({"agent_id": row["agent_id"], **data})
    for row in delegation_rows:
        try:
            data = json.loads(row["data"] or "{}")
        except Exception:
            data = {}
        result.delegation_traces.append({"agent_id": row["agent_id"], **data})
    token_replies = (
        model.replies
        if agent == "lead_delegation"
        else [reply for reply in model.replies if reply["agent_id"] == agent]
    )
    for reply in token_replies:
        result.input_tokens += int(reply["input_tokens"] or 0)
        result.output_tokens += int(reply["output_tokens"] or 0)
        result.cost_usd += float(reply["cost_usd"] or 0.0)

    for row in trace_rows:
        try:
            data = json.loads(row["data"] or "{}")
        except Exception:
            data = {}
        if data.get("event") in {
            "invalid_model_output",
            "context_budget_exceeded",
            "lead_invalid_output",
            "delegation_rejected",
        }:
            result.invalid_reasons.append(
                {"agent_id": row["agent_id"], **data}
            )
    for delegation in result.delegation_traces:
        if delegation.get("event") == "delegation_rejected":
            result.invalid_reasons.append(delegation)

    if agent == "lead_delegation":
        delegated = [
            delegation
            for delegation in result.delegation_traces
            if delegation.get("event") == "delegated"
            and isinstance(delegation.get("to_agent_id"), str)
            and delegation.get("to_agent_id")
            and delegation.get("to_agent_id") != "lead"
        ]
        delegation = delegated[-1] if delegated else None
        specialist = delegation.get("to_agent_id") if delegation else None
        task_kind = delegation.get("task_kind") if delegation else None
        objective = str(delegation.get("objective") or "") if delegation else ""
        result.delegation_to = specialist
        named = bool(delegation and specialist and task_kind and objective)
        prompt_has_objective = False
        if specialist and task_kind:
            specialist_tasks = [
                task
                for task in model.tasks
                if task.get("agent_id") == specialist and task.get("kind") == task_kind
            ]
            if specialist_tasks:
                for section in specialist_tasks[-1].get("sections") or []:
                    if section.get("name") != "lead_delegation":
                        continue
                    try:
                        section_payload = json.loads(section.get("text") or "{}")
                    except Exception:
                        section_payload = {}
                    if objective and section_payload.get("objective") == objective:
                        prompt_has_objective = True
                        break
        committed = False
        allowed_kinds = PROPOSAL_KINDS.get(specialist or "", set())
        for row in proposal_rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            if specialist and payload.get("agent_id") == specialist:
                result.proposal_kinds.append(str(row["kind"]))
                result.proposal_statuses.append(str(row["status"]))
                if row["status"] == "committed" and row["kind"] in allowed_kinds:
                    committed = True
        result.checks = {
            "lead_named_specialist": named,
            "specialist_prompt_contains_objective": prompt_has_objective,
            "specialist_proposal_committed": committed,
        }
        valid = all(result.checks.values())
    else:
        allowed_kinds = PROPOSAL_KINDS.get(agent, set())
        valid = False
        for row in proposal_rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            proposal_agent = payload.get("agent_id")
            if proposal_agent != agent:
                continue
            result.proposal_kinds.append(str(row["kind"]))
            result.proposal_statuses.append(str(row["status"]))
            if row["status"] == "committed" and row["kind"] in allowed_kinds:
                valid = True
    result.valid = valid
    if valid:
        result.final_status = "committed"
    elif result.work_statuses:
        result.final_status = result.work_statuses[-1]
    elif result.errors:
        result.final_status = f"error:{result.errors[-1]['error_type']}"
    else:
        result.final_status = "no_proposal"
    return result


def _print_result(result: ScenarioResult) -> None:
    output: dict[str, Any] = {
        "agent": result.agent,
        "scenario": result.scenario,
        "valid": result.valid,
        "model_calls": result.model_calls,
        "tools_called": result.tools_called,
        "tool_denials": result.tool_denials,
        "proposal_kinds": result.proposal_kinds,
        "proposal_statuses": result.proposal_statuses,
        "actions": result.actions,
        "final_status": result.final_status,
        "work_statuses": result.work_statuses,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cost_usd": round(result.cost_usd, 6),
    }
    if result.delegation_to:
        output["delegation_to"] = result.delegation_to
    if result.checks:
        output["checks"] = result.checks
    print(json.dumps(output, sort_keys=True))
    if not result.valid:
        print(f"--- diagnostics for {result.agent} ---")
        for reply in result.replies:
            print(
                "model_reply "
                + json.dumps(
                    {
                        "kind": reply["kind"],
                        "agent_id": reply["agent_id"],
                        "finish_reason": reply["finish_reason"],
                        "input_tokens": reply["input_tokens"],
                        "output_tokens": reply["output_tokens"],
                        "output": reply["output"],
                        "text": reply["text"],
                        "reasoning_content": reply["reasoning_content"],
                    },
                    sort_keys=True,
                    default=str,
                )
            )
        for error in result.errors:
            print("model_error " + json.dumps(error, sort_keys=True))
        for reason in result.invalid_reasons:
            print("parser_trace " + json.dumps(reason, sort_keys=True))
        for trace in result.error_traces:
            print("error_trace " + json.dumps(trace, sort_keys=True, default=str))
        for trace in result.delegation_traces:
            print("delegation_trace " + json.dumps(trace, sort_keys=True, default=str))
        for task in result.task_summaries:
            print("model_task " + json.dumps(task, sort_keys=True, default=str))


def main(argv: list[str] | None = None) -> int:
    scenario_names = [agent for agent, _scenario, _runner in SCENARIOS]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario",
        action="append",
        choices=scenario_names,
        help="Run only this scenario (repeatable). Default: all scenarios.",
    )
    parser.add_argument(
        "--max-calls",
        type=int,
        default=15,
        help="Model call cap for the lead_delegation scenario.",
    )
    args = parser.parse_args(argv)
    selected = set(args.scenario or scenario_names)
    api_key = os.environ.get("OPERATOR_MODEL_API_KEY", "").strip()
    base_url = os.environ.get("OPERATOR_MODEL_BASE_URL", "").strip()
    model_name = os.environ.get("OPERATOR_MODEL_NAME", "").strip() or "deepseek-v4.1-flash"
    if not api_key or not base_url:
        print(
            "Missing OPERATOR_MODEL_API_KEY or OPERATOR_MODEL_BASE_URL; "
            "run with uv run --env-file .env scripts/live_smoke.py",
            file=sys.stderr,
        )
        return 2
    results: list[ScenarioResult] = []
    with tempfile.TemporaryDirectory(prefix="operator-live-smoke-") as tmp:
        root = Path(tmp)
        for agent, scenario, runner in SCENARIOS:
            if agent not in selected:
                continue
            scenario_root = root / agent
            scenario_root.mkdir(parents=True, exist_ok=True)
            result = _run_scenario(
                agent,
                scenario,
                runner,
                root=scenario_root,
                base_url=base_url,
                api_key=api_key,
                model_name=model_name,
                max_calls=args.max_calls if agent == "lead_delegation" else None,
            )
            results.append(result)
            _print_result(result)
    return 0 if all(result.valid for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
