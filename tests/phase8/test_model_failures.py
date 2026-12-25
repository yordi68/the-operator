"""Phase 8 model-failure handling tests (fake transports, no network calls)."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from operator_agent.adapters.fakes import FakeServices
from operator_agent.api import create_app
from operator_agent.config import Settings
from operator_agent.contracts import parse_owner_command
from operator_agent.contracts.model import ModelResponse, ModelTask, ModelUsage
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.approved import (
    ApprovedChatModel,
    FallbackChatModel,
    ModelProviderError,
)
from operator_agent.model.scripted import ScriptedModel


def _reply_proposal(contact_id: str = "synthetic-contact") -> dict:
    return {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": contact_id,
        "claim_refs": ["forge-c1"],
        "free_text": "Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules.",
        "reason": "fixture reply",
    }


def _completion(content: str, *, model: str = "approved-test", prompt: int = 120, completion: int = 40) -> dict:
    return {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }


def _approved_model(handler, **kwargs) -> ApprovedChatModel:
    return ApprovedChatModel(
        base_url="https://model.invalid/v1",
        api_key="test-key",
        model_name=kwargs.pop("model_name", "approved-test"),
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def _reply_event_for(service, make_event, prospect_id: str, contact_id: str, suffix: str):
    service.add_prospect(
        {
            "prospect_id": prospect_id,
            "company": f"{prospect_id} Co",
            "primary_contact_id": contact_id,
            "need_type": "forge",
            "budget_credits": 1200,
            "builds": "a synthetic software release backlog",
            "need_summary": "one agreed backlog item blocking a release",
            "pilot_scope": "one agreed backlog item",
            "acceptance_reviewer": "Morgan Reviewer",
            "fixture_ref": "synthetic-fixture-v1",
        },
        [
            {
                "contact_id": contact_id,
                "name": "Casey Prospect",
                "role": "Engineering Lead",
                "email": f"{contact_id}@market.example",
                "consent": "unknown",
            }
        ],
        enqueue=False,
    )
    return service.ingest_event(
        make_event(
            f"model-failure-{suffix}",
            "reply",
            event_id=f"evt-model-failure-{suffix}",
            prospect_id=prospect_id,
            contact_id=contact_id,
            text="Can you tell me more about the scope?",
        ),
        "local-market-token",
    )


# --------------------------------------------------------------------------- short retry
def test_429_then_success_produces_one_proposal_without_deferral(
    make_harness, make_event, seed_prospect
):
    requests: list[dict] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate limited"})
        return httpx.Response(
            200,
            json=_completion(json.dumps(_reply_proposal())),
        )

    model = _approved_model(handler, sleep=sleeps.append)
    harness = make_harness(model=model)
    try:
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event(
                "retry-429",
                "reply",
                event_id="evt-retry-429",
                text="Can you tell me more about the scope?",
            ),
            harness.settings.source_token,
        )
        result = harness.service.run_until_idle()
        assert len(requests) == 2
        assert sleeps == [1.0]
        assert result["statuses"] == ["done"]
        assert result["processed"] == 1
        work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert work["status"] == "done"
        assert work["retry_count"] == 0
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 1
        actions = harness.db.fetch_all("SELECT * FROM outbox_actions")
        assert len(actions) == 1
        assert actions[0]["action_type"] == "reply"
        assert harness.services.effect_counts()["mail"] == 1
    finally:
        model.close()


def test_retry_after_longer_than_ten_seconds_skips_in_call_retry_without_sleeping():
    requests: list[dict] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "slow down"})

    model = _approved_model(handler, sleep=sleeps.append)
    task = ModelTask(
        kind="engagement.reply",
        agent_id="prospect_engagement",
        model="approved-test",
        instructions="system",
        max_output_tokens=64,
        task={"work_item_id": "work-1"},
    )
    try:
        with pytest.raises(ModelProviderError) as excinfo:
            model.invoke(task)
    finally:
        model.close()
    assert len(requests) == 1
    assert sleeps == []
    error = excinfo.value
    assert error.error_class == "transient"
    assert error.status_code == 429
    assert error.retry_after == 30.0


def test_timeouts_exhausted_defer_and_release_lease_while_other_prospect_runs(
    make_harness, make_event
):
    wall = [1_800_000_000.0]
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        # Three in-call attempts for the first prospect all time out.
        if len(requests) <= 3:
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        return httpx.Response(200, json=_completion(json.dumps(_reply_proposal("contact-two"))))

    model = _approved_model(handler, sleep=lambda _seconds: wall.__setitem__(0, wall[0]))
    harness = make_harness(model=model)
    try:
        harness.service.wall_clock = lambda: wall[0]
        first = _reply_event_for(harness.service, make_event, "prospect-one", "contact-one", "one")
        harness.clock.advance(seconds=1)
        second = _reply_event_for(harness.service, make_event, "prospect-two", "contact-two", "two")
        result = harness.service.run_until_idle()
        assert result["statuses"] == ["deferred", "done"]
        assert result["processed"] == 1
        assert len(requests) == 4
        first_work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (first["work_item_id"],)
        )
        assert first_work["status"] == "deferred"
        assert first_work["failure_cause"].startswith("model_transient:")
        assert first_work["retry_count"] == 1
        assert first_work["next_retry_at"]
        first_run = harness.db.fetch_one(
            "SELECT * FROM runs WHERE work_item_id=?", (first["work_item_id"],)
        )
        assert first_run["status"] == "deferred"
        leases = harness.db.fetch_all(
            "SELECT status FROM leases WHERE prospect_id=?", ("prospect-one",)
        )
        assert leases and all(row["status"] == "released" for row in leases)
        second_work = harness.db.fetch_one(
            "SELECT status FROM work_items WHERE work_item_id=?", (second["work_item_id"],)
        )
        assert second_work["status"] == "done"
    finally:
        model.close()


def test_run_until_idle_stops_after_three_model_failures_in_a_row(make_harness, make_event):
    model = ScriptedModel()
    model.program(
        "*",
        ModelProviderError("timeout", error_class="transient", error_label="transport_error"),
        count=4,
    )
    harness = make_harness(model=model)
    try:
        harness.service.wall_clock = lambda: 1_800_000_000.0
        work_ids = []
        for index in range(4):
            harness.clock.advance(seconds=1)
            queued = _reply_event_for(
                harness.service,
                make_event,
                f"failure-{index}",
                f"failure-contact-{index}",
                f"streak-{index}",
            )
            work_ids.append(queued["work_item_id"])
        result = harness.service.run_until_idle()
        assert result["statuses"] == ["deferred", "deferred", "deferred"]
        assert result["processed"] == 0
        statuses = [
            harness.db.fetch_one(
                "SELECT status FROM work_items WHERE work_item_id=?", (work_id,)
            )["status"]
            for work_id in work_ids
        ]
        assert statuses == ["deferred", "deferred", "deferred", "queued"]
    finally:
        pass


# --------------------------------------------------------------------------- deferred retry clock
def test_deferred_not_requeued_before_wall_time_retry_and_requeued_after(
    make_harness, make_event, seed_prospect
):
    wall = [1_800_000_000.0]

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    model = _approved_model(handler, sleep=lambda _s: None)
    harness = make_harness(model=model)
    try:
        harness.service.wall_clock = lambda: wall[0]
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event("deferred-clock", "reply", event_id="evt-deferred-clock", text="Scope?"),
            harness.settings.source_token,
        )
        first = harness.service.process_next()
        assert first["status"] == "deferred"
        work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert work["status"] == "deferred"
        # Retry time is 1 minute of real wall time, independent of market clock.
        before = harness.service.heartbeat_tick()
        assert not before.get("requeued_deferred")
        # Advancing market time does not satisfy the real-wall-time retry slot.
        harness.clock.advance(seconds=86400)
        assert not harness.service.heartbeat_tick().get("requeued_deferred")
        assert harness.db.fetch_one(
            "SELECT status FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )["status"] == "deferred"
        wall[0] += 59
        assert not harness.service.heartbeat_tick().get("requeued_deferred")
        wall[0] += 2
        tick = harness.service.heartbeat_tick()
        assert tick["requeued_deferred"] == 1
        requeued = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert requeued["status"] == "queued"
        assert requeued["next_retry_at"] is None
    finally:
        model.close()


def test_dead_lettered_after_last_retry_and_redrivable(make_harness, make_event, seed_prospect):
    wall = [1_800_000_000.0]
    fail = [True]

    class FlakyModel:
        def __init__(self) -> None:
            self.inner = ScriptedModel()

        def invoke(self, task):
            if fail[0]:
                raise ModelProviderError(
                    "model provider transport error: ReadTimeout",
                    error_class="transient",
                    error_label="transport_error",
                )
            return self.inner.invoke(task)

    model = FlakyModel()
    harness = make_harness(model=model)
    try:
        harness.service.wall_clock = lambda: wall[0]
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event("retry-ladder", "reply", event_id="evt-retry-ladder", text="Scope?"),
            harness.settings.source_token,
        )
        work_id = queued["work_item_id"]
        delays = []
        # Initial attempt + 4 retries; only after the 4th retry fails is it dead-lettered.
        for index in range(4):
            result = harness.service.process_next()
            assert result["status"] == "deferred"
            work = harness.db.fetch_one(
                "SELECT * FROM work_items WHERE work_item_id=?", (work_id,)
            )
            assert work["retry_count"] == index + 1
            expected_delay = (60, 300, 900, 3600)[index]
            delays.append(expected_delay)
            wall[0] += expected_delay
            tick = harness.service.heartbeat_tick()
            assert tick["requeued_deferred"] == 1
        dead = harness.service.process_next()
        assert dead["status"] == "dead_lettered"
        assert dead["cause"].startswith("model_transient:")
        dead_work = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_id,))
        assert dead_work["status"] == "dead_letter"
        assert dead_work["failure_cause"] == dead["cause"]
        letter = harness.db.fetch_one("SELECT * FROM dead_letters WHERE letter_id=?", (dead["letter_id"],))
        assert letter["status"] == "quarantined"
        assert letter["source_table"] == "work_items"
        assert letter["source_id"] == work_id
        assert letter["cause"] == dead["cause"]
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM dead_letters")["c"] == 1

        fail[0] = False
        command = parse_owner_command(
            {
                "command_id": "redrive-model-transient",
                "type": "redrive_dead_letter",
                "issued_at": harness.clock.now().isoformat(),
                "letter_id": dead["letter_id"],
            }
        )
        redrive = harness.service.submit_owner_command(command, harness.settings.owner_token)
        assert redrive["status"] == "applied"
        with harness.service.db.read() as conn:
            redriven = conn.execute(
                "SELECT retry_count FROM work_items WHERE status='queued' ORDER BY updated_at DESC"
            ).fetchone()
        assert redriven["retry_count"] == 0
        requeued = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_id,))
        assert requeued["status"] == "queued"
        assert requeued["failure_cause"] is None
        assert requeued["next_retry_at"] is None
        done = harness.service.run_until_idle()
        assert done["statuses"] == ["done"]
        assert harness.db.fetch_one(
            "SELECT status FROM work_items WHERE work_item_id=?", (work_id,)
        )["status"] == "done"
    finally:
        pass


# --------------------------------------------------------------------------- backup
def test_402_with_backup_answers_and_strips_reasoning_content(
    make_harness, make_event, seed_prospect
):
    primary_requests: list[dict] = []
    backup_requests: list[dict] = []

    def primary_handler(request: httpx.Request) -> httpx.Response:
        primary_requests.append(json.loads(request.content))
        return httpx.Response(402, json={"error": "no credit"})

    def backup_handler(request: httpx.Request) -> httpx.Response:
        backup_requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=_completion(json.dumps(_reply_proposal()), model="backup-model"),
        )

    primary = _approved_model(primary_handler, model_name="primary-model", sleep=lambda _s: None)
    backup = _approved_model(backup_handler, model_name="backup-model", sleep=lambda _s: None)
    model = FallbackChatModel(primary=primary, backup=backup)
    harness = make_harness(model=model)
    try:
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event("fallback-402", "reply", event_id="evt-fallback-402", text="Scope?"),
            harness.settings.source_token,
        )
        result = harness.service.run_until_idle()
        assert result["statuses"] == ["done"]
        assert len(primary_requests) == 1
        assert len(backup_requests) == 1
        assert primary.calls and primary.calls[0]["status"] == "http_402"
        assert backup.calls and backup.calls[-1]["status"] == "ok"
        work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert work["status"] == "done"
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 1
        agent_run = harness.db.fetch_one(
            "SELECT model, data FROM traces WHERE kind='agent_run' ORDER BY rowid DESC LIMIT 1"
        )
        assert agent_run["model"] == "backup-model"
        trace_events = [
            json.loads(row["data"])
            for row in harness.db.fetch_all("SELECT data FROM traces")
        ]
        fallback_trace = next(
            (item for item in trace_events if item.get("event") == "model_fallback"), None
        )
        assert fallback_trace is not None
        assert fallback_trace["from_model"] == "primary-model"
        assert fallback_trace["to_model"] == "backup-model"
        assert fallback_trace["answer_model"] == "backup-model"

        # Directly verify reasoning_content is removed from the backup request.
        task = ModelTask(
            kind="engagement.reply",
            agent_id="prospect_engagement",
            model="primary-model",
            instructions="system",
            max_output_tokens=64,
            messages=[
                {"role": "system", "content": "system"},
                {"role": "assistant", "content": None, "reasoning_content": "secret reasoning"},
                {"role": "user", "content": "next"},
            ],
            task={"work_item_id": "work-msg", "run_id": "run-msg"},
        )
        response = model.invoke(task)
        assert response.model == "backup-model"
        assert backup_requests[-1]["messages"]
        assert all("reasoning_content" not in m for m in backup_requests[-1]["messages"])
    finally:
        model.close()


def test_402_without_backup_defers_and_stops_queue(make_harness, make_event):
    wall = [1_800_000_000.0]
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(402, json={"error": "no credit"})

    model = _approved_model(handler, sleep=lambda _s: None)
    harness = make_harness(model=model)
    try:
        harness.service.wall_clock = lambda: wall[0]
        first = _reply_event_for(harness.service, make_event, "blocked-one", "contact-one", "b1")
        harness.clock.advance(seconds=1)
        second = _reply_event_for(harness.service, make_event, "blocked-two", "contact-two", "b2")
        result = harness.service.run_until_idle()
        assert result["statuses"] == ["deferred"]
        assert len(requests) == 1  # provider_blocked does not retry inside the call
        first_work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (first["work_item_id"],)
        )
        assert first_work["status"] == "deferred"
        assert first_work["failure_cause"] == "model_provider_blocked:http_402"
        assert first_work["retry_count"] == 0
        assert first_work["next_retry_at"] == "2027-01-15T08:15:00+00:00"
        second_work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (second["work_item_id"],)
        )
        assert second_work["status"] == "queued"
        leases = harness.db.fetch_all(
            "SELECT status FROM leases WHERE prospect_id=?", ("blocked-one",)
        )
        assert leases and all(row["status"] == "released" for row in leases)
        defer_traces = [
            json.loads(row["data"])
            for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='error'")
        ]
        assert any(
            item.get("event") == "model_deferred"
            and item.get("error_class") == "provider_blocked"
            for item in defer_traces
        )
    finally:
        model.close()


# --------------------------------------------------------------------------- permanent failures
def test_400_dead_letters_once_without_retry(make_harness, make_event, seed_prospect):
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(400, json={"error": "bad request"})

    model = _approved_model(handler, sleep=lambda _s: None)
    harness = make_harness(model=model)
    try:
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event("permanent-400", "reply", event_id="evt-permanent-400", text="Scope?"),
            harness.settings.source_token,
        )
        result = harness.service.process_next()
        assert result["status"] == "dead_lettered"
        assert result["error_class"] == "permanent"
        assert result["cause"] == "model_permanent:http_400"
        assert len(requests) == 1
        work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert work["status"] == "dead_letter"
        assert work["failure_cause"] == "model_permanent:http_400"
        assert work["retry_count"] == 0
        letters = harness.db.fetch_all("SELECT * FROM dead_letters")
        assert len(letters) == 1
        assert letters[0]["cause"] == "model_permanent:http_400"
        assert letters[0]["source_table"] == "work_items"
        assert letters[0]["source_id"] == queued["work_item_id"]
        run = harness.db.fetch_one(
            "SELECT status FROM runs WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert run["status"] == "failed"
        leases = harness.db.fetch_all("SELECT status FROM leases WHERE prospect_id=?", ("synthetic-team",))
        assert leases and all(row["status"] == "released" for row in leases)
        assert harness.service.process_next() is None
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM dead_letters")["c"] == 1
    finally:
        model.close()


def test_prompt_over_budget_dead_letters_once_and_charges_used_tokens(
    make_harness, make_event, seed_prospect
):
    class HugeUsageModel:
        def __init__(self) -> None:
            self.inner = ScriptedModel()
            self.calls = 0

        def invoke(self, task):
            self.calls += 1
            response = self.inner.invoke(task)
            return response.model_copy(
                update={
                    "usage": ModelUsage(
                        input_tokens=999_999,
                        output_tokens=7,
                        cost_usd=0.25,
                        latency_ms=response.usage.latency_ms,
                    )
                }
            )

    model = HugeUsageModel()
    harness = make_harness(model=model)
    try:
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event("over-budget", "reply", event_id="evt-over-budget", text="Scope?"),
            harness.settings.source_token,
        )
        result = harness.service.process_next()
        assert result["status"] == "dead_lettered"
        assert result["cause"] == "model_permanent:prompt_budget_exceeded"
        assert model.calls == 1
        work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert work["status"] == "dead_letter"
        assert work["failure_cause"] == "model_permanent:prompt_budget_exceeded"
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM dead_letters")["c"] == 1
        ledger = harness.db.fetch_all("SELECT * FROM spend_ledger")
        assert len(ledger) == 1
        assert ledger[0]["input_tokens"] == 999_999
        assert ledger[0]["output_tokens"] == 7
        assert ledger[0]["cost_usd"] == 0.25
        reservation = harness.db.fetch_one("SELECT * FROM spend_reservations")
        assert reservation["status"] == "settled"
        assert reservation["actual_usd"] == 0.25
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 0
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
        assert harness.service.process_next() is None
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM dead_letters")["c"] == 1
    finally:
        pass


def test_failure_on_turn_two_charges_turn_one_and_retry_makes_one_action(
    make_harness, make_event, seed_prospect
):
    wall = [1_800_000_000.0]
    model = ScriptedModel()
    model.program(
        "engagement.reply",
        {"tool_calls": [{"name": "read_prospect_thread", "args": {}}]},
        count=1,
    )
    model.program(
        "engagement.reply",
        ModelProviderError(
            "model provider transport error: ReadTimeout",
            error_class="transient",
            error_label="transport_error",
        ),
        count=1,
    )
    harness = make_harness(model=model)
    try:
        harness.service.wall_clock = lambda: wall[0]
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event("turn2-fail", "reply", event_id="evt-turn2-fail", text="Scope?"),
            harness.settings.source_token,
        )
        work_id = queued["work_item_id"]
        first = harness.service.process_next()
        assert first["status"] == "deferred"
        assert [call["status"] for call in model.calls] == ["ok", "error"]
        turn_one = model.calls[0]
        ledger = harness.db.fetch_all("SELECT * FROM spend_ledger")
        assert len(ledger) == 1
        assert ledger[0]["input_tokens"] == turn_one["input_tokens"]
        assert ledger[0]["output_tokens"] == turn_one["output_tokens"]
        assert ledger[0]["cost_usd"] == turn_one["cost_usd"]
        reservation = harness.db.fetch_one("SELECT * FROM spend_reservations")
        assert reservation["status"] == "settled"
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0

        wall[0] += 60
        assert harness.service.heartbeat_tick()["requeued_deferred"] == 1
        retried = harness.service.run_until_idle()
        assert retried["statuses"] == ["done"]
        actions = harness.db.fetch_all("SELECT * FROM outbox_actions WHERE work_item_id=?", (work_id,))
        assert len(actions) == 1
        assert actions[0]["action_type"] == "reply"
        receipts = harness.db.fetch_all("SELECT * FROM receipts")
        assert len(receipts) == 1
        messages = harness.db.fetch_all(
            "SELECT * FROM messages WHERE direction='outbound' AND prospect_id='synthetic-team'"
        )
        assert len(messages) == 1
        assert harness.services.effect_counts()["mail"] == 1
    finally:
        pass


# --------------------------------------------------------------------------- config / api
def test_model_timeout_and_fallback_configuration(tmp_path):
    settings = Settings.from_profile(
        "simhours-sandbox",
        env={
            "SIMHOURS_BASE_URL": "https://simhours.invalid",
            "SIMHOURS_API_KEY": "simhours-key",
            "OPERATOR_MODEL_API_KEY": "primary-key",
            "OPERATOR_SOURCE_TOKEN": "phase8-source-token",
            "OPERATOR_OWNER_TOKEN": "phase8-owner-token",
            "OPERATOR_STAKEHOLDER_TOKEN": "phase8-stakeholder-token",
            "OPERATOR_MODEL_NAME": "primary-model",
            "OPERATOR_MODEL_TIMEOUT_SECONDS": "12",
            "OPERATOR_MODEL_FALLBACK_NAME": "backup-model",
            "OPERATOR_MODEL_FALLBACK_BASE_URL": "https://backup.invalid/v1",
            "OPERATOR_MODEL_FALLBACK_API_KEY": "backup-key",
        },
    )
    assert settings.model_timeout_seconds == 12.0
    assert settings.model_retry_budget_seconds == 12.0
    assert settings.model_fallback_name == "backup-model"
    assert settings.model_fallback_base_url == "https://backup.invalid/v1"
    assert settings.model_fallback_api_key == "backup-key"

    defaults = Settings.from_profile(
        "simhours-sandbox",
        env={
            "SIMHOURS_BASE_URL": "https://simhours.invalid",
            "SIMHOURS_API_KEY": "simhours-key",
            "OPERATOR_MODEL_API_KEY": "primary-key",
            "OPERATOR_SOURCE_TOKEN": "phase8-source-token",
            "OPERATOR_OWNER_TOKEN": "phase8-owner-token",
            "OPERATOR_STAKEHOLDER_TOKEN": "phase8-stakeholder-token",
        },
    )
    assert defaults.model_timeout_seconds == 45.0
    assert defaults.model_retry_budget_seconds == 45.0
    assert defaults.model_fallback_name is None

    clock = DeterministicClock()
    services = FakeServices(clock)
    app_settings = Settings(
        profile="local",
        offline=False,
        sandbox_only=True,
        auto_process=False,
        model_provider="approved",
        model_name="primary-model",
        model_base_url="https://primary.invalid/v1",
        model_api_key="primary-key",
        model_fallback_name="backup-model",
        allow_unsigned=True,
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
    )
    app = create_app(app_settings, clock=clock, services=services)
    model = app.state.model
    try:
        assert isinstance(model, FallbackChatModel)
        assert model.primary.model_name == "primary-model"
        assert model.backup.model_name == "backup-model"
        assert model.backup.base_url == "https://primary.invalid/v1"
        assert model.backup._client.headers["authorization"] == "Bearer primary-key"
    finally:
        model.close()
